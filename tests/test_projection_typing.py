"""Editing a projection list, from the first typed prefix through an explicit pick."""
from __future__ import annotations

import pytest

from datapug.completion.engine import complete
from datapug.engine import DataSource
from datapug.sql import ColumnDef, SchemaContext, TableDef
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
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
    return DataPugApp(Session({source.id: source}))


def fields(app):
    assert app.palette.suggestions_visible
    return {entry.label for entry in app.palette.view.entries if entry.kind == "column"}


@pytest.mark.parametrize('manual', [False, True])
def test_completed_window_before_alias_is_not_an_edit_slot(manual):
    sql = 'Select x,y, row_number() over (partition by x order by y) | as calc, z\nFROM metrics'
    result = complete(sql.replace('|', ''), sql.index('|'), metrics_schema('x', 'y', 'z'), manual=manual)
    assert not result.items, [item.label for item in result.items]


@pytest.mark.parametrize('tail', [' ', '\n  ', ' weekly', '\n  m.we'])
def test_no_implicit_projection_without_a_typed_comma(tail):
    head = 'SELECT m.field1,' + '\n  m.field2' + tail
    result = complete(head + ' FROM metrics m', len(head), metrics_schema('field1', 'field2', 'weekly_metric'))
    assert not any(item.kind == 'column' or item.insert.lstrip().startswith(',') for item in result.items), (
        [(item.label, item.insert) for item in result.items])


@pytest.mark.parametrize(("prologue", "gap", "source", "qualifier"), [
    ("", ", ", "metrics AS m", "m"),
    ("", ",\n    ", "(SELECT field1, field2, weekly_metric FROM metrics) d", "d"),
    ("WITH picked AS (SELECT field1, field2, weekly_metric FROM metrics)\n", ",\n  ", "picked p", "p"),
    ("", ",\n  ", "", "metrics"),
], ids=["physical", "derived", "cte", "cached-pool"])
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
        await pilot.press(app.session.completion_keys["completion_accept"])
        expected = prior + gap + qualifier + ".weekly_metric"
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
        await pilot.press(app.session.completion_keys["completion_accept"])
        picked = "SELECT\nfield1,\nm.field2"
        assert app.editor.text == picked + tail
        assert not app.palette.suggestions_visible
        await pilot.press("space", *"scalar", "ctrl+space")
        assert not app.palette.suggestions_visible
        assert app.editor.text == picked + " scalar" + tail
        await load_editor(app, pilot, picked + tail, (2, len("m.field2")))
        await pilot.press("comma", "s", "c")
        await pilot.pause()
        assert fields(app) == {"score"}
        await pilot.press("escape")
        assert not app.palette.suggestions_visible
        assert app.editor.text == picked + ",sc" + tail
        assert not app.session.history


@async_test
async def test_typed_projection_in_indexed_dbt_model_never_emits_shadow_names(tmp_path):
    root = project(tmp_path)
    put(root, "models/upstream.sql", "select 1 as field1, 2 as field2, 3 as weekly_metric")
    path = "models/report.sql"
    head, tail = "SELECT\nfield1,\nfield2,\n  ", "\nFROM {{ ref('upstream') }}"
    put(root, path, head + tail)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(135, 42)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), path)
        await feedback_ready(app, pilot)
        app.editor.move_cursor((3, 2))
        app.editor.focus()
        await pilot.press("e", "k")
        await pilot.pause()
        assert fields(app) == {"weekly_metric"}
        await pilot.press(app.session.completion_keys["completion_accept"])
        assert app.editor.text == "SELECT\nfield1,\nfield2,\n  weekly_metric" + tail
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


def test_missing_comma_at_mid_token_leaves_qualified_prefix_and_statement_suffix_alone():
    marked = "SELECT field1, field2\n  m.me|tr_old\nFROM metrics m; SELECT 2"
    document = marked.replace("|", "")
    schema = metrics_schema("field1", "field2", "metric")
    result = complete(document, marked.index("|"), schema)
    assert not result.items
    marked = marked.replace("field2\n", "field2,\n")
    document = marked.replace("|", "")
    result = complete(document, marked.index("|"), schema)
    item, = (item for item in result.items if item.kind == "column")
    assert document[:result.context.start] + item.insert + document[result.context.end:] == (
        "SELECT field1, field2,\n  m.metric\nFROM metrics m; SELECT 2"
    )


def test_short_substring_after_explicit_comma_does_not_require_resolved_prior_fields():
    schema = metrics_schema("weekly_metric")
    head = "SELECT 1, count(*), ek"
    result = complete(head + " FROM metrics", len(head), schema)
    assert any(item.label == "weekly_metric" for item in result.items)


@pytest.mark.parametrize("projection", [
    'field1|', 'm."field1"|', 'field1 /* done */ |', 'm.field1 -- done\n  |',
    'field1 | AS label', 'm.field1 |implicit_alias', 'field1 |, field2',
    'm.field1| + m.field2', 'field1 |::text', 'field1::integer| AS n',
    'CAST(field1 AS integer) /* done */ | label, field2',
    'coalesce(field1, field2) | AS n', 'field1 + field2 /* done */ |, field2',
    'CASE WHEN field2 > 0 THEN field1 END | AS n',
    'field1 m.we|ekly', 'field1 /* gap */ wee|kly, field2',
])
def test_authored_projection_and_its_suffix_are_not_edit_slots(projection):
    marked = 'SELECT ' + projection + ' FROM metrics m JOIN other o ON true; SELECT 2'
    schema = metrics_schema('field1', 'field2', 'weekly_metric')
    result = complete(marked.replace('|', ''), marked.index('|'), schema, manual=True)
    assert not result.items, [item.label for item in result.items]


@pytest.mark.parametrize("projection", [
    'we| AS n', 'DISTINCT ON (m.field1) we|', 'field1, m.we|', 'm."we|ek"',
    'field1 + m.we|', 'field1 * we|', 'coalesce(field1, m.we|)', 'CAST(we| AS integer)',
])
def test_operand_slots_keep_partial_field_edits(projection):
    marked = 'SELECT ' + projection + ' FROM metrics m'
    result = complete(marked.replace('|', ''), marked.index('|'), metrics_schema('field1', 'weekly_metric'))
    assert any(item.kind == 'column' and 'weekly_metric' in item.insert for item in result.items)
