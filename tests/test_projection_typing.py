"""Editing a projection list, from the first typed prefix through an explicit pick."""
from __future__ import annotations

import pytest

from d8r.completion.engine import complete
from d8r.engine import DataSource
from d8r.sql import ColumnDef, SchemaContext, TableDef
from d8r.tui.app import D8RApp
from d8r.tui.session import Session
from tests.test_completion_tui import async_test, load_editor
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, workspace

pytestmark = pytest.mark.intellisense


def metrics_schema(*names):
    return SchemaContext((TableDef("metrics", columns=tuple(ColumnDef(name, "integer") for name in names)),))


@pytest.fixture
def app():
    def columns(*names):
        return {"rows": None, "columns": tuple(ColumnDef(name, "integer") for name in names)}

    source = DataSource("offline", "PostgreSQL", "", "disconnected", "postgres", datasets={
        "metrics": columns("field1", "field2", "weekly_metric", "score"),
        "unrelated": columns("weekly_other"),
    })
    return D8RApp(Session({source.id: source}))


def fields(app):
    assert app.palette.suggestions_visible
    return {entry.label for entry in app.palette.view.entries if entry.kind == "column"}


@pytest.mark.parametrize(("prologue", "gap", "source", "qualifier"), [
    ("", " ", "metrics AS m", "m"),
    ("", "\n    ", "(SELECT field1, field2, weekly_metric FROM metrics) d", "d"),
    ("WITH picked AS (SELECT field1, field2, weekly_metric FROM metrics)\n", ",\n  ", "picked p", "p"),
    ("", "\n  ", "", "metrics"),
], ids=["missing-comma", "derived-new-line", "cte-existing-comma", "cached-pool"])
@async_test
async def test_projection_typing_filters_the_current_source_and_accepts_once(app, prologue, gap, source, qualifier):
    prior = prologue + "SELECT\nfield1,\nfield2"
    tail = "\nFROM " + source if source else ""
    head = prior + gap
    cursor = (head.count("\n"), len(head.rsplit("\n", 1)[-1]))
    async with app.run_test(size=(135, 42)) as pilot:
        await load_editor(app, pilot, head + tail, cursor)
        await pilot.press("ctrl+space")
        assert "weekly_metric" in fields(app)
        assert not {"field1", "field2"} & fields(app)
        for char in "eKl":  # Interior match; keep the menu even at one and two characters.
            await pilot.press(char)
            await pilot.pause()
            head += char
            assert app.editor.text == head + tail
            columns = fields(app)
            assert "weekly_metric" in columns
            if source:
                assert "weekly_other" not in columns
        assert "score" not in columns
        app.palette.highlighted = app.palette.view.labels.index("weekly_metric")
        await pilot.press("enter")
        expected = prior + "," + gap.lstrip(",") + qualifier + ".weekly_metric" + (" " if source else "")
        assert app.editor.text == expected + tail
        assert app.editor.cursor_location == (expected.count("\n"), len(expected.rsplit("\n", 1)[-1]))
        await pilot.press("ctrl+z")
        assert app.editor.text == head + tail and not app.session.history


@async_test
async def test_typing_after_prior_pick_recomputes_and_escape_leaves_alias_alone(app):
    head, tail = "SELECT\nfield1,\nfi", " FROM metrics m"
    async with app.run_test(size=(135, 42)) as pilot:
        await load_editor(app, pilot, head + tail, (2, 2))
        await pilot.press("ctrl+space")
        app.palette.highlighted = app.palette.view.labels.index("field2")
        await pilot.press("enter")
        picked = "SELECT\nfield1,\nm.field2 "
        assert app.editor.text == picked + tail
        assert "score" in fields(app)
        await pilot.press("s", "c")
        await pilot.pause()
        assert fields(app) == {"score"}
        await pilot.press("escape", *"alar", "ctrl+space")
        assert not app.palette.suggestions_visible
        assert app.editor.text == picked + "scalar" + tail
        await pilot.press("escape")  # Re-enable completion on the authored alias; no stale fields.
        assert not app.palette.suggestions_visible
        assert not app.session.history


@async_test
async def test_typed_projection_in_indexed_dbt_model_never_emits_shadow_names(tmp_path):
    root = project(tmp_path)
    put(root, "models/upstream.sql", "select 1 as field1, 2 as field2, 3 as weekly_metric")
    path = "models/report.sql"
    head, tail = "SELECT\nfield1,\nfield2\n  ", "\nFROM {{ ref('upstream') }}"
    put(root, path, head + tail)
    app = D8RApp(workspace(tmp_path))
    async with app.run_test(size=(135, 42)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), path)
        await feedback_ready(app, pilot)
        app.editor.move_cursor((3, 2))
        app.editor.focus()
        await pilot.press("e", "k")
        await pilot.pause()
        assert fields(app) == {"weekly_metric"}
        await pilot.press("enter")
        assert app.editor.text == "SELECT\nfield1,\nfield2,\n  weekly_metric " + tail
        await pilot.press("ctrl+z")
        assert app.editor.text == head + "ek" + tail and not app.session.history


@pytest.mark.parametrize("marked", [
    'SELECT field1 "metr|" FROM metrics',
    'SELECT field1 AS metr| FROM metrics', 'SELECT field1 AS "metr|" FROM metrics',
    'SELECT count(field1) metr| FROM metrics', 'SELECT field1 AS| FROM metrics',
    "SELECT field1, 'metr|' FROM metrics", 'SELECT field1 -- metr|\nFROM metrics',
    'SELECT field1 /* keep */ metr| FROM metrics', 'SELECT field1 FROM metrics AS metr|',
    'SELECT field1, field2 metr| FROM unknown_source',
])
def test_aliases_trivia_and_unknown_sources_do_not_offer_projection_fields(marked):
    schema = metrics_schema("field1", "weekly_metric")
    result = complete(marked.replace("|", ""), marked.index("|"), schema)
    assert not any(item.kind == "column" for item in result.items)


def test_missing_comma_edit_at_mid_token_keeps_qualified_prefix_and_statement_suffix():
    marked = "SELECT field1, field2\n  m.me|tr_old\nFROM metrics m; SELECT 2"
    document = marked.replace("|", "")
    schema = metrics_schema("field1", "field2", "metric")
    result = complete(document, marked.index("|"), schema)
    item, = (item for item in result.items if item.kind == "column")
    end = result.context.end if item.end is None else item.end
    assert document[:item.start] + item.insert + document[end:] == (
        "SELECT field1, field2,\n  m.metric\nFROM metrics m; SELECT 2"
    )


def test_short_substring_after_explicit_comma_does_not_require_resolved_prior_fields():
    schema = metrics_schema("weekly_metric")
    head = "SELECT 1, count(*), ek"
    result = complete(head + " FROM metrics", len(head), schema)
    assert any(item.label == "weekly_metric" for item in result.items)
