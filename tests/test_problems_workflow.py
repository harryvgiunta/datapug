"""Problems scope, authored navigation and edit authority are independent of Run."""
from textual.widgets import Button, OptionList, TabbedContent
from textual.widgets.text_area import Selection

from datapug_dbt.dbt_analysis import analyze_file, analyze_native_sql
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.project_tools import CheckedFile, ToolFinding, ToolReport
from datapug.sql import SchemaContext
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_authoring import DbtProblems
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_problem_row_controls import actions, click_cell, visible_lines
from tests.test_query_diagnostic_tui import pilot_test


def test_coverage_distinguishes_opaque_statements_from_static_ones():
    def analyze(sql):
        return analyze_file(None, 'models/check.sql', sql, 'postgres', SchemaContext())

    assert not analyze('select 1').coverage_note
    opaque = 'select {{ arbitrary_macro() }}'
    assert analyze(opaque).coverage_note.startswith('Not analyzed: opaque Jinja')
    assert analyze('select 1; ' + opaque).coverage_note.startswith('Partial: opaque Jinja')
    for sql in ('', 'select 1' + ' ' * 128_001, 'VACUUM'):
        assert analyze_native_sql(sql, 'postgres', SchemaContext()).coverage_note.startswith('Not analyzed')
    # A dynamic fragment, an unmatched opening delimiter, or a quoted delimiter
    # must never authorize deleting a character.
    for sql in (opaque + ')', 'select (1', "select ')'", 'select 1) + 2'):
        assert all(d.replacement is None for d in analyze(sql).diagnostics)


@pilot_test
async def test_native_problems_dock_without_dbt_navigates_and_fixes_one_exact_revision(tmp_path, monkeypatch):
    app = DataPugApp(Session(data_dir=tmp_path))

    def no_project(*args, **kwargs):
        raise AssertionError('Native Problems must not read the dbt project')

    monkeypatch.setattr('datapug_dbt.tui.dbt_authoring.DbtFiles', no_project)
    async with app.run_test(size=(96, 27)) as pilot:
        assert not app.session.dbt_enabled
        editor = app.editor
        sql = 'select 1);\r\nselect 2)'
        editor.load_text(sql)
        await feedback_ready(app, pilot)
        panel = app.query_one(DbtProblems)
        first, second = panel.diagnostics
        assert first.replacement == second.replacement == ''
        app.action_dbt_problems()
        await pilot.pause()
        listing = app.query_one('#problems-output-list', OptionList)
        assert app.query_one('#result-tabs', TabbedContent).active == 'tab-problems' and listing.has_focus
        assert not panel.project_available
        prompts = [str(option.prompt) for option in listing.options]
        assert all('[FIX]' not in label and 'Quick fix' not in label for label in prompts)
        assert '1:9' in prompts[0] and '2:9' in prompts[1]
        proposed = str(actions(listing).content)
        assert '− select 1);\n+ select 1;' in proposed and 'select 2' not in proposed
        assert 'F Remove extra )' in proposed and 'Local · Undoable' in proposed
        assert 'Shift+F Ask AI' in proposed and 'Uses provider' in proposed
        await pilot.press('n')
        assert editor.has_focus and editor.cursor_location == (1, 8)
        app.action_dbt_problems()
        await pilot.pause()
        assert listing.highlighted == 1
        assert '− select 2)\n+ select 2' in str(actions(listing).content)
        await pilot.press('p')
        assert editor.cursor_location == (0, 8)
        app.action_dbt_problems()
        await pilot.pause()
        assert listing.highlighted == 0
        before = panel.site
        await pilot.press('f')
        assert editor.text == sql.replace('1)', '1') and editor.has_focus and editor.cursor_location == (0, 8)
        editor.action_undo()
        assert editor.text == sql
        await feedback_ready(app, pilot)
        assert panel.site != before
        # Even an edit+undo to identical text cannot revive an old fix.
        panel._apply(first, before, True)
        assert editor.text == sql
        assert not app.session.history


@pilot_test
async def test_short_output_keeps_both_issues_visible_and_previews_only_highlight(tmp_path):
    app = DataPugApp(Session(data_dir=tmp_path))
    async with app.run_test(size=(110, 34)) as pilot:
        sql = 'select 1);\nselect 2);'
        app.editor.load_text(sql)
        await feedback_ready(app, pilot)
        app.action_dbt_problems()
        await pilot.pause()
        listing = app.query_one('#problems-output-list', OptionList)
        assert listing.has_focus and 'Problems 2' in listing.parent.query_one('.problem-count').render_line(0).text
        for highlighted in (0, 1):
            first = visible_lines(listing, 0)[0][1]
            second = visible_lines(listing, 1)[0][1]
            assert '1:9 Extra closing parenthesis' in first and '2:9 Extra closing parenthesis' in second
            assert [line.startswith('›') for line in (first, second)] == [highlighted == 0, highlighted == 1]
            bar = actions(listing)
            painted = '\n'.join(bar.render_line(y).text for y in range(bar.size.height))
            assert f'− select {highlighted + 1});' in painted and f'+ select {highlighted + 1};' in painted
            assert bar.region.bottom <= listing.parent.region.bottom
            if not highlighted:
                await pilot.press('down')
        assert not app.session.history and app.editor.text == sql
        await pilot.press('f')
        assert app.editor.has_focus and app.editor.text == 'select 1);\nselect 2;'
        assert not app.session.history


@pilot_test
async def test_read_only_and_unverified_diagnostics_never_offer_a_local_edit(tmp_path):
    app = DataPugApp(Session(data_dir=tmp_path))
    async with app.run_test(size=(58, 24)) as pilot:
        for sql, read_only in [('select (1', False), ('select 1)', True)]:
            app.editor.load_text(sql)
            # Let the document-change handler establish the page's initial permissions first.
            await feedback_ready(app, pilot)
            app.editor.read_only = read_only
            app.action_dbt_problems()
            await pilot.pause()
            assert app.editor.read_only == read_only
            listing = app.query_one('#problems-output-list', OptionList)
            offered = str(actions(listing).content)
            assert 'Ask AI' in offered and 'Remove' not in offered and 'Undoable' not in offered
            assert ('Advice only' in offered) == read_only
            await pilot.press('f')
            assert listing.has_focus and app.editor.text == sql and not app.session.history
        app.editor.read_only = False
        await pilot.pause()
        assert 'Remove extra )' in str(actions(listing).content)
        app.editor.read_only = True
        await pilot.pause()
        assert 'Remove' not in str(actions(listing).content)


@pilot_test
async def test_checked_project_scope_jumps_by_authored_revision_and_discards_on_disable(tmp_path):
    root = project(tmp_path)
    path = 'models/a.sql'
    other = 'models/b.sql'
    ignored = 'models/generated.sql'
    for name in (path, other, ignored):
        put(root, name, 'select\n 1 as id\n')
    files = DbtFiles(root)
    checked = files.read(other)
    issue = ToolFinding(other, 'CP01', 'Keyword capitalization', True, 1, 1, 0, 6)
    report = ToolReport(root, 'sqlfluff', (CheckedFile(path, files.read(path), True),
                        CheckedFile(other, checked, True, (issue,)),
                        CheckedFile(ignored, files.read(ignored), note='excluded by project')), {})
    app = DataPugApp(Session(data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(122, 46)) as pilot:
        assert app.set_dbt_enabled(True)
        assert app.set_dbt_project_dir(str(root))
        app.open_dbt_file(str(root), path)
        await feedback_ready(app, pilot)
        panel = app.query_one(DbtProblems)
        panel.set_project_report(app._workspace_key, str(root), report)
        assert 'Cached SQLFluff: 0' in panel.status
        assert all('CP01' not in str(row) for row in panel.rows)
        app.action_dbt_problems()
        await pilot.pause()
        await pilot.press('s')
        listing = app.query_one('#problems-output-list', OptionList)
        prompts = [str(listing.get_option_at_index(i).prompt) for i in range(listing.option_count)]
        assert '2/3 files checked' in panel.status and 'Cached' in panel.status
        assert any(ignored in s and 'Not analyzed' in s for s in prompts)
        lint = next(i for i, s in enumerate(prompts) if other in s and 'CP01' in s and '1:1' in s)
        listing.highlighted = lint
        await pilot.press('enter')
        assert app._dbt_file['path'] == other and app.editor.cursor_location == (0, 0)
        await feedback_ready(app, pilot)
        panel.change_scope()
        assert 'Cached SQLFluff: 1' in panel.status
        app.editor.load_text('select 999 as changed')
        await feedback_ready(app, pilot)
        assert 'stale' in panel.status and all('CP01' not in str(row) for row in panel.rows)
        app.editor.move_cursor((0, 6))
        panel.change_scope()
        panel.select(lint)
        await pilot.pause()
        assert 'Stale' in str(actions(listing).content) and 'Ask AI' not in str(actions(listing).content)
        panel.activate()
        assert app.editor.cursor_location == (0, 6)
        await pilot.pause()
        assert str(app.screen.query_one('#problem-tools', Button).label) == 'Project SQL tools'
        assert not app.screen.query('#problem-advice')
        await pilot.press('escape')
        assert app.set_dbt_enabled(False)
        await feedback_ready(app, pilot)
        panel.set_project_report(app._workspace_key, str(root), report)
        assert not panel.project and not panel.project_available
        assert 'SQLFluff' not in panel.status


@pilot_test
async def test_problems_identifies_cached_catalog(tmp_path, d1_source):
    home = tmp_path / 'state'
    prior = Session({d1_source.id: d1_source}, data_dir=home)
    prior.save_workspace(document='select 1', source=prior.source_key(), dialect=prior.dialect)
    restored = Session(data_dir=home)
    info = restored.schema_cache_info()
    assert info
    app = DataPugApp(restored)
    async with app.run_test() as pilot:
        await feedback_ready(app, pilot)
        assert info in app.query_one(DbtProblems).status


@pilot_test
async def test_function_problems_preserves_query_and_selection_on_cancel(tmp_path):
    app = DataPugApp(Session(data_dir=tmp_path))
    async with app.run_test(size=(108, 36)) as pilot:
        app.editor.load_text('select 7')
        page = app._document_identity
        app._open_fn(new_body='select 9)')
        await feedback_ready(app, pilot)  # The function form initially focuses its name field.
        body = app.active_sql_editor()
        body.focus()
        body.selection = selection = Selection((0, 2), (0, 6))
        await pilot.pause()
        assert body.has_focus
        app.action_dbt_problems()
        await pilot.pause()
        assert app.screen.query_one('#function-problems-list').has_focus
        await pilot.press('escape')
        assert body.selection == selection and body.has_focus
        app.action_dbt_problems()
        await pilot.pause()
        await pilot.press('enter')
        await pilot.pause()
        assert app.function_mode and body.has_focus and body.cursor_location == (0, 8)
        assert app._document_identity == page and app.editor.text == 'select 7'


async def click_problem(pilot, listing, text):
    index = next(i for i in range(listing.option_count) if text in str(listing.get_option_at_index(i).prompt))
    line, painted = visible_lines(listing, index)[0]
    await click_cell(pilot, listing, line, len(painted) // 2)


@pilot_test
async def test_file_level_skipped_and_clean_report_rows_open_their_own_targets(tmp_path):
    root = project(tmp_path)
    clean, unmapped, skipped = ('models/clean.sql', 'models/unmapped.sql', 'models/skipped.sql')
    for path in (clean, unmapped, skipped):
        put(root, path, 'select\n  1\n')
    files = DbtFiles(root)
    finding = ToolFinding(unmapped, 'TMP', 'Templater failed', False, None, None, None, None)
    report = ToolReport(root, 'sqlfluff', (CheckedFile(clean, files.read(clean), True),
                        CheckedFile(unmapped, files.read(unmapped), True, (finding,)),
                        CheckedFile(skipped, files.read(skipped), note='Ignored by tool')), {})
    app = DataPugApp(Session(data_dir=tmp_path / 'state', dbt_root=root))
    async with app.run_test(size=(124, 48)) as pilot:
        app.open_dbt_file(str(root), unmapped)
        await feedback_ready(app, pilot)
        app.editor.move_cursor((1, 2))
        panel = app.query_one(DbtProblems)
        panel.set_project_report(app._workspace_key, str(root), report)
        app.action_dbt_problems()
        await pilot.pause()
        await pilot.press('s')
        listing = app.query_one('#problems-output-list', OptionList)
        await click_problem(pilot, listing, 'No SQLFluff findings')
        assert app._dbt_file['path'] == clean and app.editor.has_focus
        app.action_dbt_problems()
        await pilot.pause()
        await click_problem(pilot, listing, 'Templater failed')
        assert app._dbt_file['path'] == unmapped and app.editor.has_focus
        assert app.editor.cursor_location == (1, 2)  # A file-level result has no verified token.
        app.action_dbt_problems()
        await pilot.pause()
        await click_problem(pilot, listing, 'Not analyzed')
        assert app._dbt_file['path'] == skipped
        assert 'Uses provider' in str(app.screen.query_one('#problem-advice', Button).label)
        assert await pilot.click('#problem-tools')
        await pilot.pause()
        assert app.screen.query_one('#tool-scope').value == 'current' and not app.session.history


@pilot_test
async def test_index_warning_opens_verified_yaml_mark_or_project_resolution(tmp_path):
    root = project(tmp_path)
    props = 'models/properties.yml'
    yaml = 'models:\r\n  - name: customers\r\n    columns: [id}\r\n'
    put(root, props, yaml)
    put(root, 'target/manifest.json', '{incomplete')
    app = DataPugApp(Session(data_dir=tmp_path / 'state', dbt_root=root))
    async with app.run_test(size=(130, 48)) as pilot:
        app.editor.load_text('select 9 as unrelated')
        await feedback_ready(app, pilot)
        app.action_dbt_problems()
        await pilot.pause()
        listing = app.query_one('#problems-output-list', OptionList)
        await click_problem(pilot, listing, 'Invalid YAML')
        assert app._dbt_file['path'] == props and app.editor.has_focus
        assert app.editor.cursor_location == app.editor.document.get_location_from_index(yaml.index('}'))
        await feedback_ready(app, pilot)
        app.action_dbt_problems()
        await pilot.pause()
        await click_problem(pilot, listing, 'manifest.json')
        assert app.screen.query_one('#problem-compile', Button).display
        assert await pilot.click('#problem-config')
        await pilot.pause()
        assert app._dbt_file['path'] == 'dbt_project.yml' and app.editor.has_focus
        assert (root / props).read_bytes() == yaml.encode() and not app.session.history
