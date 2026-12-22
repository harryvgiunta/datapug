"""Live diagnostics belong to authored SQL cells, not SQL text or Run results."""
import asyncio
import os
import socket
import sys
from types import SimpleNamespace

from textual.widgets.text_area import Selection

from datapug.ai import sql_completion
from datapug.tui.app import DataPugApp
from datapug.tui.diagnostic_style import supports_undercurl
from datapug.tui.query_editor import RelationHover
from datapug.tui.session import Session
from tests.test_alias_navigation_tui import cell, wait_for_hover
from tests.test_dbt_analysis import feedback_ready
from tests.test_query_diagnostic_tui import pilot_test, rendered_at


@pilot_test
async def test_typing_disconnected_alias_marks_only_x_and_explains_without_run(monkeypatch):
    session = Session()
    session.update_settings(intellisense=False)
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(args)
        raise AssertionError('Live editor feedback must be offline')

    monkeypatch.setattr(session, 'run_all', forbidden)
    monkeypatch.setattr(sql_completion, 'complete_sql', forbidden)
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    app = DataPugApp(session)
    async with app.run_test(size=(140, 48)) as pilot:
        editor = app.editor
        popup = editor.parent.query_one(RelationHover)
        assert not session.source_connected() and not session.dbt_enabled
        sql = 'select * from table t where x.id = 5'
        x = sql.index('x.id')
        editor.focus()
        await pilot.press(*sql)
        await feedback_ready(app, pilot)
        assert editor.text == sql and not popup.display
        errors = [p for p in editor._dbt_diagnostics if p.severity == 'error']
        assert [(p.start, p.end) for p in errors] == [(x, x + 1)]
        mark = rendered_at(editor, (0, x))
        assert mark.text == 'x' and mark.style.underline
        assert mark.style.color == editor.get_component_rich_style('query--error', partial=True).color
        assert not rendered_at(editor, (0, x - 1)).style.underline
        assert not rendered_at(editor, (0, x + 1)).style.underline
        assert '4:3' not in editor.render_line(0).render(app.console)

        await pilot.hover(editor, offset=cell(editor, x))
        await wait_for_hover(pilot, popup)
        assert popup.display and errors[0].message in popup._body.content.plain
        editor.move_cursor((0, x))
        await pilot.press('f9')
        assert popup.display and popup.problem == errors[0] and editor.has_focus
        await pilot.press('shift+right', 't')
        assert editor.text == sql.replace('x.id', 't.id') and not popup.display
        assert not rendered_at(editor, (0, x)).style.underline
        await feedback_ready(app, pilot)
        assert not [p for p in editor._dbt_diagnostics if p.severity == 'error']

        # Switch with a freshly broken document in the debounce window.
        editor.load_text(sql)
        prior = app._document_identity
        app.action_new_query()
        editor.load_text('select 1')
        await feedback_ready(app, pilot)
        clean_page = app._document_identity
        assert not editor._dbt_diagnostics and not popup.display
        assert not any(s.style and s.style.underline for s in editor.render_line(0))
        app.open_page(prior)
        await feedback_ready(app, pilot)
        assert editor.text == sql and rendered_at(editor, (0, x)).style.underline
        app.open_page(clean_page)
        assert editor.text == 'select 1' and not popup.display
        assert not any(s.style and s.style.underline for s in editor.render_line(0))
        assert not session.history and not calls


@pilot_test
async def test_full_command_offsets_survive_crlf_wrap_tabs_and_folding():
    app = DataPugApp(Session())
    async with app.run_test(size=(122, 48)) as pilot:
        editor = app.editor
        editor.soft_wrap = True
        prefix = "WITH unused AS (\r\n SELECT 'x.id' AS note\r\n) SELECT 0;\r\n"
        # A long wide-character comment forces another visual row before the error.
        sql = (prefix + 'UPDATE ledger AS t SET balance = 0 WHERE /*' + '\u754c' * 74
               + '*/\r\n\t/*\u754c*/x.id = 5 RETURNING t.id;')
        editor.load_text(sql)
        editor.focus()
        start = sql.rindex('x.id')
        loc = editor.document.get_location_from_index
        editor.move_cursor((0, 0))
        await pilot.press('shift+f7')
        assert 0 in editor._collapsed
        await feedback_ready(app, pilot)
        assert [(p.start, p.end) for p in editor._dbt_diagnostics if p.severity == 'error'] == [(start, start + 1)]
        assert editor.wrapped_document.get_offsets(3), 'wide comment should wrap'
        editor.move_cursor(loc(start))
        await pilot.pause()
        assert rendered_at(editor, loc(start)).text == 'x'
        assert rendered_at(editor, loc(start)).style.underline
        assert not rendered_at(editor, loc(start + 1)).style.underline
        assert not rendered_at(editor, loc(sql.rindex('t.id'))).style.underline
        assert editor.text == sql and not app.session.history


@pilot_test
async def test_compositor_serializes_curved_error_without_changing_sql_ink_or_selection(monkeypatch, parquet_source):
    # Pilot's driver is deliberately headless: simulate only the terminal capability.
    monkeypatch.setattr('datapug.tui.query_editor.supports_undercurl', lambda app: True)
    session = Session({parquet_source.id: parquet_source})
    session.update_settings(intellisense=False)
    app = DataPugApp(session)
    async with app.run_test(size=(140, 48)) as pilot:
        editor = app.editor
        clean = 'SELECT id FROM data a'
        field = clean.index('id')
        editor.load_text(clean)
        editor.focus()
        editor.move_cursor((0, 0))
        await feedback_ready(app, pilot)
        before = rendered_at(editor, (0, field)).style
        assert not before.underline

        sql = clean + ' JOIN data b ON a.id = b.label'
        editor.load_text(sql)
        await feedback_ready(app, pilot)
        marked = rendered_at(editor, (0, field)).style
        assert marked.underline and marked.color == before.color and marked.bgcolor == before.bgcolor
        warned = rendered_at(editor, (0, sql.index('label'))).style
        assert warned.underline and warned.color == editor.get_component_rich_style('query--warning', partial=True).color
        rgb = editor.get_component_styles('query--error').color
        sgr = f'\x1b[4:3;58:2::{rgb.r}:{rgb.g}:{rgb.b}m'
        frame = app.screen._compositor.render_full_update().render_segments(app.console)
        assert frame.count(sgr) == 1 and sgr + 'id\x1b[0m' in frame
        assert '\x1b' not in editor.render_line(0).text
        assert '4:3;58:' not in app.export_screenshot()

        popup = editor.parent.query_one(RelationHover)
        assert await pilot.hover(editor, offset=cell(editor, field))
        async with asyncio.timeout(5):
            while not popup.display:
                await pilot.pause()
        assert popup.problem is not None and popup.insight is not None
        assert (popup.problem.start, popup.problem.end, popup.problem.severity) == (field, field + 2, 'error')
        assert 'ambiguous' in popup.problem.message.casefold()
        assert popup.insight.title == 'id' and 'ambiguous' in popup.insight.note.casefold()
        reason, note = popup.problem.message, popup.insight.note
        assert reason in popup._body.content.plain and note in popup._body.content.plain
        editor.selection = Selection((0, field + 2), (0, field))
        await pilot.press('f9')
        assert popup.display and reason in popup._body.content.plain and note in popup._body.content.plain
        assert editor.selected_text == 'id' and editor.text == sql and editor.has_focus
        assert rendered_at(editor, (0, field)).style.underline
        await pilot.press('escape')
        editor.load_text('SELECT 2')
        assert not popup.display
        await feedback_ready(app, pilot)
        assert '\x1b[4:3' not in app.screen._compositor.render_full_update().render_segments(app.console)


def test_capability_is_conservative_and_override_only_applies_to_color_tty(monkeypatch):
    app = SimpleNamespace(is_headless=False, no_color=False)
    stream = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(sys, '__stdout__' if os.name == 'nt' else '__stderr__', stream)
    for key in ('DATAPUG_UNDERCURL', 'NO_COLOR', 'TERM_PROGRAM', 'TMUX', 'STY'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('TERM', 'xterm-256color')
    assert not supports_undercurl(app)
    monkeypatch.setenv('TERM', 'xterm-kitty')
    assert supports_undercurl(app)
    monkeypatch.setenv('TMUX', 'outer-kitty')
    assert not supports_undercurl(app)
    monkeypatch.setenv('DATAPUG_UNDERCURL', '1')
    assert supports_undercurl(app)
    monkeypatch.setenv('NO_COLOR', '1')
    assert not supports_undercurl(app)
    monkeypatch.delenv('NO_COLOR')
    monkeypatch.setenv('TERM', 'dumb')
    assert not supports_undercurl(app)
    monkeypatch.setenv('TERM', 'xterm-kitty')
    stream.isatty = lambda: False
    assert not supports_undercurl(app)
