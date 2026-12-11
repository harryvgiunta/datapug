"""Real Textual/Pilot completion coverage; providers are deterministic async seams."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import wraps
from time import monotonic

import pytest
from textual.widgets import Input, OptionList, Static, Tree

from datapug.ai import sql_completion
from datapug.ai.client import AIConfig, AIUsage
from datapug.ai.sql_completion import AICompletion
from datapug.tui.app import DataPugApp
from datapug.tui.palette import CommandPalette
from datapug.tui.session import Session
from tests.test_native_engine import postgres_source

pytestmark = pytest.mark.intellisense


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


def configured(source, **settings):
    session = Session({source.id: source})
    session.update_settings(ai=AIConfig("https://provider.invalid/v1", "test", "private-test-key"),
                            remember_ai_key=False, **settings)
    return session


async def load_editor(app, pilot, document, cursor):
    app.editor.load_text(document)
    app.editor.move_cursor(cursor)
    app.editor.focus()
    await pilot.pause()


@pytest.mark.parametrize("document,cursor,insert,expected", [
    ("SELECT\n d.laxbel FROM data d WHERE id > 0", (1, 5), "label",
     "SELECT\n d.label FROM data d WHERE id > 0"),
    ('SELECT\n d."laxbel" FROM data d', (1, 6), '"label"',
     'SELECT\n d."label" FROM data d'),
    ("SELECT low('X') FROM data", (0, 10), "lower",
     "SELECT lower('X') FROM data"),
    ("SELECT * FROM da AS d", (0, 16), "data", "SELECT * FROM data AS d"),
])
@async_test
async def test_absolute_spans_suffixes_and_single_undo(parquet_source, document, cursor, insert, expected):
    app = DataPugApp(configured(parquet_source))
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, document, cursor)
        await pilot.press("ctrl+space")
        view = app.palette.view
        assert view is not None
        index = next(i for i, entry in enumerate(view.entries)
                     if entry.insert == insert or (entry.kind == "function" and entry.label.casefold() == insert))
        app.palette.highlighted = index
        await pilot.press(app.session.completion_keys["completion_accept"])
        assert app.editor.text == expected
        app.palette.close()
        await pilot.press("ctrl+z")
        assert app.editor.text == document
        assert not app.session.history


@async_test
async def test_typing_select_star_opens_from_completion(parquet_source):
    app = DataPugApp(configured(parquet_source))
    async with app.run_test(size=(120, 35)) as pilot:
        await load_editor(app, pilot, "", (0, 0))
        await pilot.press(*"SELECT", "space", "*")
        await pilot.pause(0.05)
        assert app.editor.text == "SELECT *" and app.editor.cursor_location == (0, 8)
        assert app.palette.suggestions_visible
        assert app.palette.view is not None and app.palette.view.labels[0] == "FROM"
        await pilot.press(app.session.completion_keys["completion_accept"])
        assert app.editor.text == "SELECT * FROM "
        assert app.editor.cursor_location == (0, 14)
        await pilot.press("ctrl+z")
        assert app.editor.text == "SELECT *"


@async_test
async def test_column_first_completion_and_auto_complete_preferences(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(120, 35)) as pilot:
        async def first_column():
            await load_editor(app, pilot, "SELECT ", (0, 7))
            await pilot.pause(0.05)
            assert app.palette.suggestions_visible and app.palette.view is not None
            assert app.palette.view.entries[0].kind == "column"
            await pilot.press(session.completion_keys["completion_accept"])

        async def open_preferences():
            await pilot.press("ctrl+comma")
            settings = app.screen
            navigation = settings.query_one("#settings-sidebar", OptionList)
            navigation.highlighted = navigation.get_option_index("autocomplete")
            await pilot.pause()
            await pilot.press("right")
            return settings, settings.query_one("#settings-menu", OptionList)

        await first_column()
        assert app.editor.text == "SELECT d.id FROM data AS d" and app.editor.cursor_location == (0, 11)
        assert not app.palette.suggestions_visible
        await pilot.press("comma")
        assert app.palette.suggestions_visible
        app.palette.highlighted = next(i for i, item in enumerate(app.palette.view.entries) if item.label == "label")
        await pilot.press(session.completion_keys["completion_accept"])
        assert app.editor.text == "SELECT d.id,d.label FROM data AS d"
        assert session.run(app.editor.text, record=False).rows == [[1, "alpha"], [2, "beta"], [3, None]]
        await pilot.press("ctrl+z")
        assert app.editor.text == "SELECT d.id, FROM data AS d"
        await pilot.press("ctrl+z", "ctrl+z")
        assert app.editor.text == "SELECT " and not session.history

        settings, menu = await open_preferences()
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.action == "completion-auto-from")
        await pilot.press("enter")
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.action == "completion-qualify-columns")
        await pilot.press("enter", "escape", "escape")
        assert not session.completion_auto_from and not session.completion_qualify_columns
        await load_editor(app, pilot, "SELECT i", (0, 8))
        await pilot.press("ctrl+space")
        assert app.palette.view is not None
        assert "id" in app.palette.view.labels, app.palette.view.labels
        app.palette.highlighted = next(i for i, item in enumerate(app.palette.view.entries) if item.kind == "column" and item.label == "id")
        await pilot.press(session.completion_keys["completion_accept"])
        assert app.editor.text == "SELECT id"

        settings, menu = await open_preferences()
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.action == "completion-auto-from")
        await pilot.press("enter", "escape", "escape")
        await first_column()
        assert app.editor.text == "SELECT id FROM data"
        restored = Session()
        assert restored.completion_auto_from and not restored.completion_qualify_columns


@async_test
async def test_cte_projection_acceptance_and_persisted_auto_from_toggle(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    prefix = ("WITH picked AS (SELECT d.label FROM data d),\n"
              "other AS (SELECT d.id FROM data d)\nSELECT ")
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, prefix + "picked", (2, len("SELECT picked")))
        await pilot.press(".")
        await pilot.pause(0.05)
        assert app.palette.suggestions_visible and app.palette.view is not None
        assert set(app.palette.view.labels) == {"picked.*", "picked.label"}
        app.palette.highlighted = app.palette.view.labels.index("picked.*")
        await pilot.press(session.completion_keys["completion_accept"])
        assert app.editor.text == prefix + "p.* FROM picked AS p"
        assert app.editor.cursor_location == (2, len("SELECT p.*"))
        outcome = session.run(app.editor.text, record=False)
        assert outcome.ok and outcome.rows == [["alpha"], ["beta"], [None]]
        app.palette.close()
        await pilot.press("ctrl+z")
        assert app.editor.text == prefix + "picked."

        await pilot.press("ctrl+comma")
        settings = app.screen
        navigation = settings.query_one("#settings-sidebar", OptionList)
        navigation.highlighted = navigation.get_option_index("autocomplete")
        await pilot.pause()
        await pilot.press("right")
        menu = settings.query_one("#settings-menu", OptionList)
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.action == "completion-auto-cte-from")
        await pilot.press("enter", "escape", "escape")
        assert session.completion_auto_from and not session.completion_auto_cte_from
        assert not Session().completion_auto_cte_from
        await load_editor(app, pilot, prefix + "picked.", (2, len("SELECT picked.")))
        await pilot.press("ctrl+space")
        assert app.palette.view is not None
        app.palette.highlighted = app.palette.view.labels.index("picked.*")
        await pilot.press(session.completion_keys["completion_accept"])
        assert app.editor.text == prefix + "picked.*"


@async_test
async def test_accept_cte_and_clause_after_generated_alias_then_run(parquet_source):
    app = DataPugApp(configured(parquet_source))
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, "WITH picked ", (0, 12))
        accept = app.session.completion_keys["completion_accept"]
        await pilot.press("ctrl+space", accept, "s", "e", "l", accept)
        app.editor.insert("id FROM data) SELECT * FROM pic")
        await pilot.press("ctrl+space", accept)
        assert app.editor.text.endswith("FROM picked AS p")
        await pilot.press("ctrl+space")
        assert app.palette.view.labels[:3] == ["WHERE", "JOIN", "LEFT JOIN"]
        await pilot.press(accept)
        app.editor.insert("p.id = 2")
        await pilot.press("ctrl+enter")
        await app.workers.wait_for_complete()
        assert app._main_outcome.ok and app._main_outcome.rows == [[2]]


@pytest.mark.parametrize("body_first", [False, True])
@async_test
async def test_nested_with_opens_completion_in_next_cte_body(parquet_source, body_first):
    app = DataPugApp(configured(parquet_source))
    first = ("with\n(\n    SELECT d.id, d.label FROM data AS d\n) as prior" if body_first else
             "WITH prior AS (WITH nested AS (SELECT id, label FROM data) SELECT * FROM nested)")
    document = first + ",\nstuffy as "
    async with app.run_test(size=(120, 35)) as pilot:
        await load_editor(app, pilot, document, (document.count("\n"), len("stuffy as ")))
        await pilot.press("(")
        await pilot.pause(0.05)
        assert app.editor.text == document + "("
        assert app.palette.suggestions_visible and app.palette.view is not None
        assert app.palette.view.labels[0] == "SELECT"
        accept = app.session.completion_keys["completion_accept"]
        await pilot.press(accept, "*")
        await pilot.pause(0.05)
        assert app.palette.suggestions_visible and app.palette.view.labels[0] == "FROM"
        await pilot.press(accept)
        assert app.palette.suggestions_visible
        index = next(i for i, entry in enumerate(app.palette.view.entries)
                     if entry.kind == "cte" and entry.label == "prior")
        app.palette.highlighted = index
        await pilot.press(accept)
        assert app.editor.text == document + "(SELECT * FROM prior AS p"
        assert not app.session.history


@async_test
async def test_local_only_signature_and_stable_highlight(parquet_source, monkeypatch):
    requested = asyncio.Event()

    async def provider(*args, **kwargs):
        requested.set()
        return ()

    monkeypatch.setattr(sql_completion, "complete_sql", provider)
    app = DataPugApp(configured(parquet_source))
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, "SELECT d FROM data d", (0, 8))
        await pilot.press(".")
        # An accidental automatic request must have time to cross the real 750 ms debounce.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(requested.wait(), 1)
        await pilot.press("ctrl+space")
        assert app.palette.suggestions_visible and set(app.palette.view.labels) == {"d.id", "d.label"}
        await pilot.press("down")
        assert app.palette.view.labels[app.palette.highlighted] == "d.label"
        await pilot.press("ctrl+space", app.session.completion_keys["completion_accept"])
        assert app.editor.text == "SELECT d.label FROM data d"
        await load_editor(app, pilot, "SELECT coalesce(1, ", (0, 19))
        await pilot.press("ctrl+space")
        assert app.palette.view is not None and app.palette.view.signature is not None
        assert app.palette.view.signature.active_parameter == 1
        assert "coalesce" in app.palette.details.content.plain.casefold()
        await pilot.press("escape", "left", "right")
        assert not app.palette.is_open
        assert not requested.is_set()
        app.update_settings(intellisense=False)
        await pilot.press("escape", "ctrl+space", "ctrl+shift+space")
        assert not app.palette.is_open and not requested.is_set() and not app.session.intellisense


@async_test
async def test_escape_from_closed_palette_keeps_commands_but_not_sql_completion(parquet_source):
    from datapug.tui.settings import SettingsScreen

    app = DataPugApp(configured(parquet_source))
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, "SEL", (0, 3))
        app.palette.close()  # A hidden popup doesn't mean completion was muted.
        await pilot.press("escape", "enter", "s", "e", "l", "ctrl+space", "tab")
        await pilot.pause()
        assert app.editor.text == "SEL\nsel "
        assert app.palette.view is None and not app.palette.details.display
        assert app.session.intellisense

        await pilot.press("backslash", *"settings")
        await pilot.pause()
        assert app.palette.view.phase == "command"
        await pilot.press(app.session.completion_keys["completion_accept"])
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        await pilot.press("escape")  # Close Settings; don't toggle the editor.
        assert app.editor.text == "SEL\nsel "
        await load_editor(app, pilot, "SELECT l FROM data", (0, 8))
        await pilot.press("a")
        await pilot.pause()
        assert app.palette.view is None
        await pilot.press("escape")
        assert app.palette.is_open and any("label" in entry.insert for entry in app.palette.view.entries)


@async_test
async def test_escape_mutes_history_and_queued_sync_together(parquet_source):
    session = configured(parquet_source)
    assert session.run("SELECT 42").ok
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, "SEL", (0, 3))
        await pilot.press("ctrl+space")
        assert any(entry.replace_document for entry in app.palette.view.entries)
        # Toggle before the already-queued timer gets an event-loop turn.
        app.palette.queue_sync()
        app.palette.escape()
        await pilot.pause()
        assert app.palette.view is None and not app.palette.is_open
        await pilot.press("escape")
        assert any(entry.replace_document for entry in app.palette.view.entries)


@pytest.mark.parametrize("action,delta", [("completion_accept", 0), ("completion_previous", -1), ("completion_next", 1)])
@async_test
async def test_space_binding_only_handles_visible_suggestions(parquet_source, action, delta):
    from datapug.tui.settings import SettingsScreen

    app = DataPugApp(configured(parquet_source))
    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.press("ctrl+comma", "end", "right")
        settings = app.screen
        assert isinstance(settings, SettingsScreen) and settings.menu == "keys"
        menu = settings.query_one("#settings-menu", OptionList)
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == action)
        await pilot.press("enter", "space", "enter")
        assert app.screen is settings  # Saved, rather than rejecting the recorded Space.
        await pilot.press("escape", "escape")

        await load_editor(app, pilot, "-- ordinary text", (0, len("-- ordinary text")))
        assert not app.palette.is_open
        await pilot.press("space")
        assert app.editor.text == "-- ordinary text "

        first_line = "SELECT c FROM data c"
        document = first_line + "\n" + "\n".join("-- remaining document" for _ in range(50))
        caret = (0, len("SELECT c"))
        await load_editor(app, pilot, document, caret)
        await pilot.press("ctrl+space")
        palette = app.palette
        assert palette.suggestions_visible and palette.option_count > 1
        if not delta:
            palette.highlighted = next(i for i, entry in enumerate(palette.view.entries) if entry.insert == "c.label")
        highlighted = palette.highlighted
        await pilot.press("space")
        if delta:
            assert palette.highlighted == (highlighted + delta) % palette.option_count
            assert app.editor.text == document and app.editor.cursor_location == caret
        else:
            assert app.editor.text == document.replace(first_line, "SELECT c.label FROM data c", 1)
            assert app.editor.cursor_location == (0, len("SELECT c.label"))

        await load_editor(app, pilot, document, caret)
        await pilot.press("ctrl+space")
        app.editor.scroll_to(y=30, animate=False)
        await pilot.pause()
        assert palette.is_open and not palette.suggestions_visible
        await pilot.press("space")
        assert app.editor.text == document[:caret[1]] + " " + document[caret[1]:]


@pytest.mark.parametrize("source_fixture,table", [("parquet_source", "data"), ("d1_source", "records")])
@async_test
async def test_quality_function_table_then_column_completion(request, source_fixture, table):
    source = request.getfixturevalue(source_fixture)
    session = Session({source.id: source})
    session.install_quality_functions()
    app = DataPugApp(session)
    document = f"SELECT * FROM dq_missing_percent({table[:2]});"
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, document, (0, len(document) - 2))
        await pilot.press("ctrl+space")
        app.palette.highlighted = next(i for i, entry in enumerate(app.palette.view.entries)
                                       if entry.kind == "table" and entry.insert == table)
        await pilot.press(session.completion_keys["completion_accept"], "comma")
        await pilot.pause()
        assert app.palette.is_open
        view = app.palette.view
        assert {entry.label for entry in view.entries} == {"id", "label"}
        assert view.signature.active_parameter == 1
        assert "field:identifier" in app.palette.details.content.plain
        assert app.editor.has_focus
        before = f"SELECT * FROM dq_missing_percent({table},);"
        assert app.editor.text == before
        assert session.column_reference(before, table, "label", offset=len(before) - 2) == '"label"'
        app.palette.highlighted = next(i for i, entry in enumerate(view.entries) if entry.label == "label")
        await pilot.press(session.completion_keys["completion_accept"])
        query = f"SELECT * FROM dq_missing_percent({table},label);"
        assert app.editor.text == query
        assert not session.history
        app.palette.close()
        await pilot.press("ctrl+z")
        assert app.editor.text == before
        outcome = session.run(query, record=False)
        assert outcome.ok, outcome.error
        assert float(outcome.rows[0][0]) == pytest.approx(100 / 3)


@pytest.mark.parametrize(("request_key", "phase"), [("ctrl+space", "argument"), ("f4", "ai")])
@pytest.mark.parametrize("key,expected,cursor", [
    ("tab", "SELECT d.label FROM data d", (0, len("SELECT d.label"))),
    ("enter", "SELECT d.la\n FROM data d", (1, 0)),
], ids=["tab-accepts", "enter-inserts-newline"])
@async_test
async def test_default_keys_with_a_visible_proposal(parquet_source, monkeypatch, request_key, phase,
                                                    key, expected, cursor):
    async def suggest(config, request, **kwargs):
        return (AICompletion("label", "Complete the column name"),)

    monkeypatch.setattr(sql_completion, "complete_sql", suggest)
    app = DataPugApp(configured(parquet_source))
    original = "SELECT d.la FROM data d"
    caret = (0, len("SELECT d.la"))
    async with app.run_test(size=(120, 40)) as pilot:
        await load_editor(app, pilot, original, caret)
        await pilot.press(request_key)
        await pilot.pause()
        assert app.palette.suggestions_visible and app.palette.view.phase == phase
        await pilot.press(key)
        assert app.editor.text == expected and app.editor.cursor_location == cursor
        assert app.editor.has_focus and not app.session.history
        await pilot.press("ctrl+z")
        assert app.editor.text == original and app.editor.cursor_location == caret


@async_test
async def test_ai_multiline_preview_manual_acceptance_and_permissions(parquet_source, monkeypatch):
    requests = []
    ready = asyncio.Event()

    async def provider(config, request, *, on_usage):
        on_usage("request", None)
        on_usage("usage", AIUsage(11, 4, 15))
        requests.append(request)
        ready.set()
        return (AICompletion("label,\n  id", "Two cached columns"),)

    monkeypatch.setattr(sql_completion, "complete_sql", provider)
    session = configured(parquet_source, ai_allow_schema_refreshes=False, ai_auto_accept=True)
    app = DataPugApp(session)
    original = "SELECT la FROM data"
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, original, (0, 9))
        await pilot.press("f4")
        await asyncio.wait_for(ready.wait(), 2)
        await pilot.pause()
        assert len(requests) == 1 and requests[0].allow_schema is False
        assert requests[0].dialect == "duckdb"
        assert (requests[0].start, requests[0].end) == (7, 9)
        assert app.editor.text == original
        assert app.palette.view.phase == "ai"
        stats = session.ai_usage()["inline"]
        assert (stats["requests"], stats["total_tokens"], stats["accepts"]) == (1, 15, 0)
        assert "label,\n  id" in app.palette.details.content.plain
        assert app.palette.details.region.bottom <= app.editor.content_region.bottom
        await pilot.press(session.completion_keys["completion_accept"])
        assert app.editor.text == "SELECT label,\n  id FROM data"
        assert app.editor.cursor_location == (1, 4)
        assert session.ai_usage()["inline"]["accepts"] == 1
        assert session.ai_usage()["inline"]["manual_accepts"] == 1 and not session.ai_usage()["inline"]["auto_accepts"]
        await pilot.press("ctrl+z")
        assert app.editor.text == original
        assert not session.history and not session.fns
        assert Session({parquet_source.id: parquet_source}).ai_usage()["inline"]["accepts"] == 1


@async_test
async def test_automatic_ai_only_after_real_typing_idle(parquet_source, monkeypatch):
    requests = []
    requested_at = []
    ready = asyncio.Event()

    async def provider(config, request, *, on_usage):
        requested_at.append(monotonic())
        requests.append(request)
        ready.set()
        return (AICompletion("label"),)

    monkeypatch.setattr(sql_completion, "complete_sql", provider)
    previous = configured(parquet_source, ai_completion=True)
    previous.save_workspace(document="SELECT la FROM data", source=previous.source_key(),
                            dialect="duckdb", cursor=[0, 9])
    session = Session({parquet_source.id: parquet_source})
    assert session.ai_completion
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.pause(0.85)
        assert app.editor.text == "SELECT la FROM data"
        assert not requests  # Stored nonempty startup draft is not typing.
        app._restore_page({"id": "restored-offline-page", "document": "SELECT l FROM data",
                           "cursor": [0, 8], "source": session.source_key(), "dialect": "duckdb"})
        app.editor.focus()
        await pilot.pause()
        await pilot.press("left", "right")
        await pilot.pause(0.85)
        assert not requests
        typed_at = monotonic()
        await pilot.press("a")
        await pilot.pause(0.1)
        if monotonic() - typed_at < 0.7:
            assert not requests
        await asyncio.wait_for(ready.wait(), 3)
        assert requested_at[0] - typed_at >= 0.7
        await pilot.pause()
        assert len(requests) == 1
        assert app.editor.text == "SELECT la FROM data"
        assert app.palette.view.phase == "ai"
        await pilot.press("escape")
        await pilot.press("b", "ctrl+space", "f4")
        await pilot.pause(0.85)
        assert app.palette.view is None and not app.palette.details.display
        assert len(requests) == 1 and session.ai_completion
        await pilot.press("escape")
        await pilot.pause(0.85)
        assert len(requests) == 1  # Resuming local offers isn't an AI request.
        assert app.palette.is_open and app.palette.view.phase == "argument"
        assert any(entry.kind == "column" and "label" in entry.insert for entry in app.palette.view.entries)
        ready.clear()
        await pilot.press("e")
        await asyncio.wait_for(ready.wait(), 3)
        assert len(requests) == 2


@pytest.mark.parametrize("change", ["escape", "escape-roundtrip", "escape-after-rebind", "text", "caret",
                                    "source", "schema", "functions", "provider", "provider-roundtrip", "headers",
                                    "page", "mode", "off", "automatic-off", "blur"])
@async_test
async def test_late_ai_response_is_never_published(parquet_source, monkeypatch, change):
    started, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def provider(config, request, *, on_usage):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # Simulate a transport that races cancellation and still completes.
            await release.wait()
        completed.set()
        return (AICompletion("label", "obsolete provider response"),)

    monkeypatch.setattr(sql_completion, "complete_sql", provider)
    keys = {"completion_toggle": "f2"} if change == "escape-after-rebind" else {}
    session = configured(parquet_source, ai_completion=change == "automatic-off", completion_keys=keys)
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, "SELECT la FROM data", (0, 9))
        await pilot.press("ctrl+shift+space")
        await asyncio.wait_for(started.wait(), 2)
        if change in {"escape", "escape-roundtrip", "escape-after-rebind"}:
            await pilot.press("escape")
            if change == "escape-roundtrip":
                await pilot.press("escape")
        elif change == "text":
            await pilot.press("x", "ctrl+z")
        elif change == "caret":
            await pilot.press("left")
        elif change == "source":
            session.sources[session.active_id] = replace(parquet_source)
        elif change == "schema":
            session.refresh_schema()
        elif change == "functions":
            session.save_fn("local_rows", "", "SELECT id FROM data", "")
        elif change == "provider":
            session.ai_config = replace(session.ai_config, model="other-provider-model")
        elif change == "provider-roundtrip":
            original = session.active_ai_provider
            session.save_ai_provider("Other provider", session.ai_config, remember=False)
            session.select_ai_provider(original)
        elif change == "headers":
            session.update_settings(ai=replace(session.ai_config, headers="X-Device: changed"))
        elif change == "page":
            await pilot.press("ctrl+n")
            await load_editor(app, pilot, "SELECT la FROM data", (0, 9))
        elif change == "mode":
            app.action_query_to_fn()
        elif change == "off":
            app.update_settings(intellisense=False)
        elif change == "automatic-off":
            app.update_settings(ai_completion=False)
        elif change == "blur":
            app.query_one("#results-table").focus()
        expected = app.editor.text
        release.set()
        await asyncio.wait_for(completed.wait(), 2)
        await pilot.pause()
        assert app.editor.text == expected
        assert app.palette.view is None or app.palette.view.phase != "ai"
        assert "obsolete provider response" not in app.palette.details.content.plain
        assert not session.history
        if change == "escape-after-rebind":
            await pilot.press("ctrl+space")
            assert app.palette.is_open  # Cancelling an AI request no longer mutes SQL suggestions.


@async_test
async def test_function_parameters_invalidate_ai_and_keep_query_isolated(parquet_source, d1_source, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def provider(config, request, *, on_usage):
        on_usage("request", None)
        requests.append(request)
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        on_usage("usage", AIUsage(6, 3, 9))
        return (AICompletion("@minimum"),)

    monkeypatch.setattr(sql_completion, "complete_sql", provider)
    session = configured(parquet_source)
    session.register(d1_source, activate=False)
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, "SELECT id FROM data", (0, 7))
        app.action_query_to_fn()
        await pilot.pause()
        form = app.function_editor
        form._select_target(d1_source.id)
        form.query_one("#fn-params", Input).value = "minimum"
        body = form.query_one("#fn-body")
        body.load_text("SELECT @mi")
        body.move_cursor((0, 10))
        body.focus()
        await pilot.pause()
        await pilot.press("ctrl+shift+space")
        await asyncio.wait_for(started.wait(), 2)
        assert requests[0].parameters == ("minimum",)
        assert requests[0].dialect == "sqlite"
        form.query_one("#fn-params", Input).value = "other"
        await pilot.pause()
        release.set()
        await pilot.pause()
        palette = form.query_one(CommandPalette)
        assert palette.view is None or palette.view.phase != "ai"
        assert body.text == "SELECT @mi"
        inline = session.ai_usage(session.source_key(d1_source.id))["inline"]
        assert (inline["requests"], inline["total_tokens"], inline["accepts"]) == (1, 9, 0)
        assert not session.ai_usage(session.source_key(parquet_source.id))["inline"]["requests"]
        assert app.editor.text == "SELECT id FROM data"
        assert not session.functions_for(d1_source.id)


@async_test
async def test_provider_errors_are_sanitized_and_exit_cancels(parquet_source, monkeypatch):
    async def failing(config, request, *, on_usage):
        raise RuntimeError("secret-api-key https://user:password@provider.invalid/private")

    monkeypatch.setattr(sql_completion, "complete_sql", failing)
    app = DataPugApp(configured(parquet_source))
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, "SELECT la FROM data", (0, 9))
        await pilot.press("ctrl+shift+space")
        await pilot.pause()
        text = app.palette.details.content.plain
        assert "unavailable" in text
        assert "secret-api-key" not in text and "password" not in text
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def pending(config, request, *, on_usage):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(sql_completion, "complete_sql", pending)
        await pilot.press("ctrl+shift+space")
        await asyncio.wait_for(started.wait(), 2)
        app.exit()
        await asyncio.wait_for(cancelled.wait(), 2)


@async_test
async def test_d1_forward_cte_never_requests_physical_distinct_values(d1_source, monkeypatch):
    session = Session({d1_source.id: d1_source})
    session.update_settings(value_cache_enabled=True)
    reads = []

    def distinct(source, dataset, column, **kwargs):
        reads.append((dataset, column))
        return [], False

    monkeypatch.setattr(session, "distinct_values", distinct)
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        async def request(document):
            await load_editor(app, pilot, document, (0, len(document)))
            await pilot.press("ctrl+space")
            await app.workers.wait_for_complete()

        await request('WITH c AS (SELECT label FROM records), "RECORDS" AS (SELECT 1 AS label) '
                      "SELECT * FROM c WHERE label = 'a")
        assert reads == []
        await request("SELECT * FROM records WHERE label = 'a")
        assert reads == [('"records"', "label")]


@async_test
async def test_cached_local_completion_remains_available_while_query_busy(parquet_source, monkeypatch):
    session = configured(parquet_source)

    def forbidden(*args, **kwargs):
        raise AssertionError("Completion must not acquire a database connection")

    monkeypatch.setattr(session, "distinct_values", forbidden)
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        session.busy = "Query running"
        await load_editor(app, pilot, "SEL", (0, 3))
        await pilot.press("ctrl+space")
        assert "SELECT" in app.palette.view.labels
        await load_editor(app, pilot, "SELECT d.la FROM data d", (0, 11))
        await pilot.press("ctrl+space")
        assert any(entry.insert.rstrip() == "label" for entry in app.palette.view.entries)
        assert app.palette.is_open
        assert not session.history
        session.busy = ""


@pytest.mark.parametrize("document", [
    "SELECT sum(id) FROM data",
    "SELECT suum(id) FROM data",
    "SELECT suum /*a /*nested*/ b*/ (id) FROM data",
])
@async_test
async def test_accepting_existing_call_enters_arguments_without_duplication(parquet_source, document):
    app = DataPugApp(configured(parquet_source))
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, document, (0, 9))
        await pilot.press("ctrl+space")
        app.palette.highlighted = next(i for i, entry in enumerate(app.palette.view.entries)
                                       if entry.kind == "function" and entry.label.casefold() == "sum")
        await pilot.press(app.session.completion_keys["completion_accept"])
        expected = document.replace("suum", "sum", 1)
        assert app.editor.text == expected
        assert app.editor.cursor_location == (0, expected.index("(id)") + 1)
        if expected != document:
            app.palette.close()
            await pilot.press("ctrl+z")
            assert app.editor.text == document
        assert not app.session.history


@async_test
async def test_long_ai_preview_scrolls_without_focus_or_hidden_acceptance(parquet_source, monkeypatch):
    insertion = "label\n" + "\n".join(f"-- explanatory line {index}" for index in range(18)) + "\nAS final_probe"
    async def provider(*args, **kwargs):
        return (AICompletion(insertion, "Multiline SQL continuation"),)
    monkeypatch.setattr(sql_completion, "complete_sql", provider)
    app = DataPugApp(configured(parquet_source))
    document = "SELECT la FROM data\n" + "\n".join("-- remaining document" for _ in range(50))
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, document, (0, 9))
        await pilot.press("f4")
        await pilot.pause()
        details = app.palette.details
        assert app.palette.view.phase == "ai" and details.display
        for _ in range(12):
            await pilot.press("alt+down")
        await pilot.pause()
        assert "final_probe" in app.export_screenshot()
        assert app.focused is app.editor and app.editor.text == document
        app.editor.scroll_to(y=30, animate=False)
        await pilot.pause()
        assert not details.display
        await pilot.press("tab")
        assert app.editor.text == document[:9] + "   " + document[9:]
        assert app.editor.cursor_location == (0, 12) and app.editor.has_focus


def tree_nodes(node):
    for child in node.children:
        yield child
        yield from tree_nodes(child)


async def select_tree_node(app, pilot, node):
    parent = node.parent
    while parent is not None:
        parent.expand()
        parent = parent.parent
    await pilot.pause()
    tree = app.query_one("#schema-tree", Tree)
    tree.focus()
    tree.move_cursor(node)
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()


@pytest.mark.parametrize("source_fixture", ["parquet_source", "d1_source"])
@async_test
async def test_explorer_table_acceptance_uses_identity_and_native_alias(request, source_fixture):
    from datapug.sql import relation_parts
    source = request.getfixturevalue(source_fixture)
    session = Session({source.id: source})
    app = DataPugApp(session)
    table = session.schema.tables[0]
    name = relation_parts(table.name, dialect=source.dialect)[-1]
    document = "SELECT * FROM " + name[:2]
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, document, (0, len(document)))
        tree = app.query_one("#schema-tree", Tree)
        node = next(node for node in tree_nodes(tree.root) if isinstance(node.data, dict)
                    and node.data.get("kind") == "dataset" and node.data.get("name") == table.name)
        await select_tree_node(app, pilot, node)
        assert " AS " in app.editor.text
        assert app.focused is app.editor and not session.history
        result = session.run(app.editor.text, record=False)
        assert result.ok and result.rows == [[1, "alpha"], [2, "beta"], [3, None]]


@async_test
async def test_explorer_column_uses_caret_statement_not_prior_alias(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    document = "SELECT a.id FROM data a;\nSELECT  FROM data b"
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, document, (1, len("SELECT ")))
        tree = app.query_one("#schema-tree", Tree)
        next(node for node in tree_nodes(tree.root) if isinstance(node.data, dict)
             and node.data.get("kind") == "dataset").expand()
        await pilot.pause()
        node = next(node for node in tree_nodes(tree.root) if isinstance(node.data, dict)
                    and node.data.get("kind") == "column" and node.data.get("name") == "label")
        await select_tree_node(app, pilot, node)
        assert app.editor.text == 'SELECT a.id FROM data a;\nSELECT b."label" FROM data b'
        results = session.run_all(app.editor.text, record=False)
        assert all(result.ok for result in results)
        assert results[-1].rows == [["alpha"], ["beta"], [None]]


@async_test
async def test_explorer_qualified_postgres_table_keeps_schema_prefix(postgres_source):
    from datapug.engine import execute_sql, refresh_source_schema
    from datapug.sql import relation_parts, quote_identifier
    source = postgres_source
    execute_sql(source, "CREATE TEMP TABLE explorer_probe(id INTEGER)")
    execute_sql(source, "INSERT INTO explorer_probe VALUES (42)")
    refresh_source_schema(source)
    session = Session({source.id: source})
    table = session.schema.table_by_name("explorer_probe")
    namespace = relation_parts(table.name)[0]
    document = "SELECT * FROM " + quote_identifier(namespace) + ".expl"
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, document, (0, len(document)))
        tree = app.query_one("#schema-tree", Tree)
        node = next(node for node in tree_nodes(tree.root) if isinstance(node.data, dict)
                    and node.data.get("kind") == "dataset" and node.data.get("name") == table.name)
        await select_tree_node(app, pilot, node)
        result = session.run(app.editor.text, record=False)
        assert result.ok and result.rows == [[42]]


@async_test
async def test_typed_join_keyword_and_default_alias_acceptance(parquet_source):
    app = DataPugApp(configured(parquet_source))
    document = "SELECT * FROM data d "
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, document, (0, len(document)))
        accept = app.session.completion_keys["completion_accept"]
        await pilot.press("i", "n", "n", accept, "d", "a", accept)
        assert app.editor.text == document + "INNER JOIN data AS d2"
        app.editor.insert(" ON d.id = d2.id ORDER BY d.id")
        result = app.session.run(app.editor.text, record=False)
        assert result.ok and result.rows == [[1, "alpha", 1, "alpha"], [2, "beta", 2, "beta"], [3, None, 3, None]]


@async_test
async def test_alias_prefix_offers_all_fields_and_undoes_once(parquet_source):
    app = DataPugApp(configured(parquet_source))
    document = "SELECT c FROM data c"
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, document, (0, len("SELECT c")))
        await pilot.press("ctrl+space")
        entries = app.palette.view.entries
        assert {"c.id", "c.label"} <= {entry.insert.rstrip() for entry in entries}
        app.palette.highlighted = next(i for i, entry in enumerate(entries) if entry.insert.rstrip() == "c.label")
        await pilot.press(app.session.completion_keys["completion_accept"])
        assert app.editor.text == "SELECT c.label FROM data c"
        assert app.editor.cursor_location == (0, len("SELECT c.label"))
        assert not app.palette.suggestions_visible
        assert app.session.run(app.editor.text, record=False).rows == [["alpha"], ["beta"], [None]]
        await pilot.press("ctrl+z")
        assert app.editor.text == document


@async_test
async def test_accept_table_projection_and_join_predicate_chain():
    from datapug.engine import DataSource
    from datapug.sql import ColumnDef, ForeignKey, RoutineDef, relation_name

    history = relation_name("comp", "history")
    calendar = relation_name("core", "emp_calendar_latest")
    source = DataSource("offline", "PostgreSQL", "", "disconnected", "postgres", datasets={
        history: {"rows": None, "columns": (ColumnDef("employee_id", "integer"),
                                               ColumnDef("bonus_percent", "numeric")),
                  "foreign_keys": (ForeignKey(("employee_id",), calendar, ("employee_id",)),)},
        calendar: {"rows": None, "columns": (ColumnDef("employee_id", "integer"),
                                                ColumnDef("position", "text"))},
    }, routines=(RoutineDef("pg_catalog.aclexplode", ("aclitem[]",), "record", kind="table"),
                 RoutineDef("pg_catalog.count", ("any",), "bigint", kind="aggregate")))
    app = DataPugApp(Session({source.id: source}))

    async def accept(pilot, predicate):
        assert app.palette.is_open and app.palette.suggestions_visible
        app.palette.highlighted = next(i for i, item in enumerate(app.palette.view.entries) if predicate(item))
        await pilot.press(app.session.completion_keys["completion_accept"])

    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, "hist", (0, 4))
        await pilot.press("ctrl+space")
        await accept(pilot, lambda item: item.kind == "table" and item.table == history)
        tail = f" FROM {history} AS h"
        assert app.editor.text == "SELECT " + tail
        assert app.editor.cursor_location == (0, len("SELECT "))
        await accept(pilot, lambda item: item.kind == "column" and "employee_id" in item.insert)
        first = "SELECT h.employee_id"
        assert app.editor.text == first + tail and app.editor.cursor_location == (0, len(first))
        assert not app.palette.suggestions_visible
        await pilot.press("comma", "space")
        assert not any(item.kind == "column" and "employee_id" in item.insert for item in app.palette.view.entries)
        await accept(pilot, lambda item: item.kind == "column" and "bonus_percent" in item.insert)
        second = "SELECT h.employee_id, h.bonus_percent"
        assert app.editor.text == second + tail and app.editor.cursor_location == (0, len(second))
        await pilot.press("ctrl+z")
        assert app.editor.text == first + ", " + tail

        # FROM is a relation slot; accepting a default must never begin a
        # nested catalog-function call chain when actual tables are known.
        prefix = "SELECT h.employee_id FROM "
        await load_editor(app, pilot, prefix, (0, len(prefix)))
        await pilot.press("ctrl+space")
        assert app.palette.view.entries[0].kind in {"table", "cte", "schema"}
        assert "FROM" not in app.palette.view.labels

        join = f"SELECT h.employee_id FROM {history} AS h LEFT JOIN {calendar} AS ecl ON h.employee_id"
        await load_editor(app, pilot, join, (0, len(join)))
        await pilot.press("ctrl+space")
        assert "ecl.employee_id" in app.palette.view.entries[0].insert
        await pilot.press(app.session.completion_keys["completion_accept"])
        assert app.editor.text.rstrip() == join + " = ecl.employee_id"

        predicate = app.editor.text.rstrip() + " WHERE h.employee_id"
        await load_editor(app, pilot, predicate, (0, len(predicate)))
        await pilot.press("ctrl+space")
        assert {"=", "IN", ">"} <= set(app.palette.view.labels)
        await accept(pilot, lambda item: item.label == "=")
        assert app.editor.text == predicate + " = "
        assert app.editor.cursor_location == (0, len(app.editor.text))
        assert app.palette.is_open and not app.session.history


@async_test
async def test_grouping_hint_and_full_qualified_star_group_acceptance(parquet_source):
    app = DataPugApp(configured(parquet_source))
    document = "SELECT d.*, count(*) AS n FROM data d"
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, document, (0, len(document)))
        await pilot.press("ctrl+enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "GROUP BY" in str(app.query_one("#results-error", Static).content)
        app.editor.insert(" GROUP BY ")
        await pilot.press("ctrl+space", app.session.completion_keys["completion_accept"], "ctrl+enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "GROUP BY d.id, d.label" in app.editor.text
        assert app._main_outcome.ok
        assert sorted(app._main_outcome.rows, key=lambda row: row[0]) == [
            [1, "alpha", 1], [2, "beta", 1], [3, None, 1]]


@async_test
async def test_sql_colors_refresh_on_edit_undo_redo_and_load(parquet_source):
    app = DataPugApp(configured(parquet_source))
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, "SELECT 1", (0, 6))

        def color():
            return app.editor.get_line(0).get_style_at_offset(app.console, 1)

        keyword = color()
        app.editor.history.checkpoint()
        app.editor.replace("custom", (0, 0), (0, 6))
        app.editor.history.checkpoint()
        identifier = color()
        assert identifier != keyword
        app.editor.undo()
        assert color() == keyword
        app.editor.redo()
        assert color() == identifier
        app.editor.load_text("SELECT 2")
        assert color() == keyword


@pytest.mark.parametrize("lead", ["", "SELECT * FROM "])
@async_test
async def test_accepting_schema_prefix_narrows_postgres_popup(lead):
    from datapug.engine.datasources import DataSource
    from datapug.sql import ColumnDef, relation_name

    recruiter = relation_name("hrdw", "recruiter")
    in_schema = {relation_name("recruiting", name) for name in ("applications", "candidates")}
    source = DataSource("postgres", "PostgreSQL", "", "disconnected", "postgres",
                        datasets={name: {"rows": None, "columns": (ColumnDef("id", "integer"),)}
                                  for name in sorted(in_schema | {recruiter})})
    app = DataPugApp(Session({source.id: source}))
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, lead, (0, len(lead)))
        await pilot.press(*"recrui")
        await pilot.pause()
        assert app.palette.is_open and app.palette.highlighted == 0
        entries = app.palette.view.entries
        assert (entries[0].kind, entries[0].insert) == ("schema", "recruiting.")
        assert any(entry.table == recruiter for entry in entries)

        await pilot.press(app.session.completion_keys["completion_accept"])
        await pilot.pause()
        assert app.editor.text == lead + "recruiting."
        assert app.editor.cursor_location == (0, len(app.editor.text))
        assert app.palette.is_open
        assert {entry.table for entry in app.palette.view.entries} == in_schema

        await pilot.press("ctrl+z")
        assert app.editor.text == lead + "recrui"
        assert not app.session.history


@pytest.mark.parametrize("scenario", ["fresh", "qualified", "after_semicolon", "dismissed", "new_page"])
@async_test
async def test_postgres_table_first_typing_needs_no_manual_completion(postgres_source, scenario):
    from uuid import uuid4
    from datapug.engine import execute_sql, refresh_source_schema
    from datapug.sql import relation_name

    namespace = "etl_" + uuid4().hex
    relation = relation_name(namespace, "dataset_symbol")
    execute_sql(postgres_source, f'CREATE SCHEMA "{namespace}"')
    try:
        execute_sql(postgres_source, f"CREATE TABLE {relation} (id integer)")
        refresh_source_schema(postgres_source)
        session = Session({postgres_source.id: postgres_source})
        app = DataPugApp(session)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            prefix = "SELECT 1; " if scenario == "after_semicolon" else ""
            if prefix:
                await load_editor(app, pilot, prefix, (0, len(prefix)))
            await pilot.press("e", "t")
            await pilot.pause()
            assert app.palette.is_open
            if scenario in {"dismissed", "new_page"}:
                await pilot.press("escape")
                assert not app.palette.is_open
                if scenario == "new_page":
                    await pilot.press("ctrl+n", "e", "t")
            await pilot.press("l")
            await pilot.pause()
            if scenario in {"dismissed", "new_page"}:
                assert app.palette.view is None
                await pilot.press("escape")
            assert app.palette.is_open
            assert any(entry.table == relation and entry.kind == "table" for entry in app.palette.view.entries)
            typed = "etl"
            if scenario == "qualified":
                await pilot.press(*namespace[3:], ".")
                await pilot.pause()
                assert any(entry.table == relation for entry in app.palette.view.entries)
                await pilot.press(*"dataset_symbol")
                await pilot.pause()
                typed = namespace + ".dataset_symbol"
            index = next(i for i, entry in enumerate(app.palette.view.entries)
                         if entry.table == relation and entry.kind == "table")
            steps = (index - app.palette.highlighted) % app.palette.option_count
            await pilot.press(*(["down"] * steps), session.completion_keys["completion_accept"])
            await pilot.pause()
            assert app.editor.text == prefix + f"SELECT  FROM {relation} AS ds"
            assert app.editor.cursor_location == (0, len(prefix + "SELECT "))
            app.palette.close()
            await pilot.press("ctrl+z")
            assert app.editor.text == prefix + typed
            assert not session.history
    finally:
        execute_sql(postgres_source, f'DROP SCHEMA "{namespace}" CASCADE')
