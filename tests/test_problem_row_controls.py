"""Real Problems list input; stop at the AI boundary without running a model."""
import pytest
from textual.widgets import OptionList, Static

from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.project_tools import CheckedFile, ToolFinding, ToolReport
from datapug.tui.app import DataPugApp
from datapug.tui.problems import ProblemsPanel
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_query_diagnostic_tui import pilot_test


def visible_lines(listing, option):
    """Read the painted option, including its wrapped continuations."""
    area = listing.scrollable_content_region
    lines = []
    for y in range(area.height):
        strip = listing.render_line(y)
        if any(seg.style and seg.style.meta.get('option') == option for seg in strip):
            lines.append((y, strip.text.rstrip()))
    assert lines, f'Option {option} is not visible'
    return lines


async def click_cell(pilot, listing, line, column):
    area = listing.scrollable_content_region
    assert await pilot.click(listing, offset=(area.x - listing.region.x + column, area.y - listing.region.y + line))
    await pilot.pause()


def actions(listing):
    return listing.parent.query_one('.problem-actions', Static)


async def click_action(pilot, listing, label):
    bar = actions(listing)
    for y in range(bar.size.height):
        text = bar.render_line(y).text
        if label in text:
            assert await pilot.click(bar, offset=(text.index(label), y))
            await pilot.pause()  # A function repair runs after the modal dismisses.
            return
    raise AssertionError(f'{label} is not visible in {bar.content}')


@pytest.mark.parametrize('function', [False, True], ids=['output', 'function'])
@pilot_test
async def test_wrapped_row_label_and_fix_use_clicked_problem(tmp_path, monkeypatch, function):
    app = DataPugApp(Session(data_dir=tmp_path))
    calls = []
    monkeypatch.setattr(app, 'fix_problem', lambda message: calls.append(app.active_sql_editor().cursor_location))
    sql = 'select 1);\nselect 2)'

    # Move the highlight after Textual has queued the click's selection message.
    # Neither the label nor the selected action may follow that newer highlight.
    def move_highlight(event):
        if isinstance(event, OptionList.OptionSelected) and event.option_id == '1':
            event.option_list.highlighted = 0

    async with app.run_test(size=(66, 27 if not function else 40), message_hook=move_highlight) as pilot:
        if function:
            app.editor.load_text('select 42')
            app._open_fn(new_body=sql)
        else:
            app.editor.load_text(sql)
        await feedback_ready(app, pilot)
        editor = app.active_sql_editor()
        editor.focus()
        selector = '#function-problems-list' if function else '#problems-output-list'

        async def open_first():
            app.action_dbt_problems()
            await pilot.pause()
            listing = app.screen.query_one(selector, OptionList)
            await pilot.press('home')
            assert listing.has_focus and listing.highlighted == 0
            return listing

        listing = await open_first()
        # Navigating the toolbar must not grant its focused button an edit or provider shortcut.
        await pilot.press('shift+tab')
        assert not listing.has_focus and 'Shift+F' not in str(actions(listing).content)
        await pilot.press('f', 'shift+f')
        assert editor.text == sql and not calls
        listing.focus()
        listing.styles.width = 24  # Force wrapping even with the new short label.
        await pilot.pause()
        lines = visible_lines(listing, 1)
        assert len(lines) > 1  # Actually hit a continuation of the second row.
        line, text = lines[-1]
        await click_cell(pilot, listing, line, len(text) - 1)
        assert editor.has_focus and editor.cursor_location == (1, 8) and not calls

        editor.move_cursor((0, 0))
        listing = await open_first()
        await pilot.press('down')
        assert '− select 2)' in str(actions(listing).content)
        await click_action(pilot, listing, 'Ask AI')
        assert calls == [(1, 8)] and editor.text == sql

        listing = await open_first()
        await pilot.press('down')
        await click_action(pilot, listing, 'Remove extra )')
        assert editor.has_focus and editor.text == sql[:-1] and editor.cursor_location == (1, 8)
        assert calls == [(1, 8)] and not app.session.history
        if function:
            assert app.function_mode and app.editor.text == 'select 42'


@pilot_test
async def test_project_page_fix_shortcut_clean_rows_and_republication(tmp_path, monkeypatch):
    home = project(tmp_path)
    path, clean, skipped = 'models/rules.sql', 'models/clean.sql', 'models/skipped.sql'
    statement = 'select 1;\n'
    put(home, path, statement * 102)
    for name in (clean, skipped):
        put(home, name, statement)
    files = DbtFiles(home)
    issues = tuple(ToolFinding(path, 'CP01', 'Keyword capitalization', True, i + 1, 1,
                               i * len(statement), i * len(statement) + 6) for i in range(102))
    report = ToolReport(home, 'sqlfluff', (
        CheckedFile(path, files.read(path), True, issues), CheckedFile(clean, files.read(clean), True),
        CheckedFile(skipped, files.read(skipped), note='excluded by tool'),
    ), {})
    app = DataPugApp(Session(data_dir=tmp_path / 'workspace'))
    calls = []
    advice = []

    def request(message, *, advice_only=False):
        if advice_only:
            advice.append(message)
        else:
            calls.append((app._dbt_file['path'], app.editor.cursor_location))

    monkeypatch.setattr(app, 'fix_problem', request)
    invalidate = False

    def change_scope_before_delivery(event):
        nonlocal invalidate
        if invalidate and isinstance(event, OptionList.OptionSelected):
            invalidate = False
            app.query_one(ProblemsPanel).change_scope()

    async with app.run_test(size=(152, 52), message_hook=change_scope_before_delivery) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
        app.open_dbt_file(str(home), path)
        await feedback_ready(app, pilot)
        panel = app.query_one(ProblemsPanel)
        panel.set_project_report(app._workspace_key, str(home), report)
        app.action_dbt_problems()
        await pilot.pause()
        await pilot.press('s', 'end', 'enter')
        listing = app.screen.query_one('#dbt-problems-list', OptionList)
        assert listing.has_focus and listing.highlighted == 1
        assert listing.get_option_at_index(1).id == '100'
        await pilot.press('home', 'shift+f')  # Page controls have no provider action.
        assert not actions(listing).display and not calls and not advice
        await pilot.press('down', 'down')
        assert 'Remove' not in str(actions(listing).content)
        await click_action(pilot, listing, 'Ask AI')
        assert calls == [(path, (101, 0))]

        app.action_dbt_problems()
        await pilot.pause()
        await pilot.press('up', 'shift+f')
        assert calls == [(path, (101, 0)), (path, (100, 0))]

        app.action_dbt_problems()
        await pilot.pause()
        await pilot.press('down', 'down', 'shift+f')
        assert listing.has_focus and not actions(listing).display and len(calls) == 2 and not advice
        await pilot.press('down')
        assert 'Not analyzed: excluded by tool' in str(listing.highlighted_option.prompt)
        assert 'Advice only' in str(actions(listing).content)
        await click_action(pilot, listing, 'Ask AI')
        assert len(advice) == 1 and 'excluded by tool' in advice[0] and app._dbt_file['path'] == path
        listing.focus()
        await pilot.press('up', 'up')
        invalidate = True
        await click_action(pilot, listing, 'Ask AI')
        assert not invalidate and not panel.project and len(calls) == 2
