"""Drive optional assistant, review and onboarding gestures without live services."""
import asyncio
import json

import httpx
import pytest
import yaml
from textual.widgets import Button, Input, OptionList, Static, TextArea

from datapug.ai import client
from datapug.ai.evidence import fixture_models
from datapug.tui.app import DataPugApp
from datapug.tui.evidence import AttachmentScreen, RegressionScreen
from datapug.tui.session import Session
from tests.omp_test_support import finish_chat, install_omp, project_app, script_steps, send_chat
from tests.test_ai_client import CONFIG, completed, stream_response
from tests.test_ai_evidence import example
from tests.test_dbt_exchange import project, put
from tests.test_dbt_investigation import KEY, report
from tests.test_execution_destinations import select_model_command
from tests.test_native_tui import async_test
from tests.test_setup_guide_tui import activate


async def until(pilot, predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await pilot.pause()


def visible_text(screen, key):
    return str(screen.query_one('#' + key, Static).content)


@async_test
async def test_receipt_paging_dismissal_and_forgetting_have_different_effects(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(130, 48)) as pilot:
        scope = app.dreams.identity()
        store = app.dreams.store
        store.enable(scope)
        for n in range(10):
            app.editor.load_text(f'select {n} as a_private_value')
            await pilot.press('f5')
            await app.workers.wait_for_complete()
        app.editor.focus()
        app.editor.move_cursor(app.editor.document.end)
        await pilot.press('backslash', *'dreams', session.completion_keys['completion_accept'])
        screen = app.screen
        evidence = visible_text(screen, 'dream-evidence').splitlines()
        assert evidence[0] == 'Linked receipts 3–10 of 10 (UTC)' and len(evidence) == 9
        assert not screen.query_one('#dream-later').display
        assert await pilot.click('#dream-earlier')
        earlier = visible_text(screen, 'dream-evidence').splitlines()
        assert earlier[0] == 'Linked receipts 1–8 of 10 (UTC)' and earlier[3:] == evidence[1:7]
        assert len(set(earlier[1:3] + evidence[1:])) == 10 and not screen.query_one('#dream-earlier').display
        assert await pilot.click('#dream-later')
        assert visible_text(screen, 'dream-evidence').splitlines() == evidence
        assert await pilot.click('#dream-explain')
        assert 'Configure an AI provider' in visible_text(screen, 'dream-message') and not screen.query_one('#dream-send').display
        assert await pilot.click('#dream-dismiss')
        view = store.view(scope)
        assert not view.cards and view.receipt_count == 10
        assert not screen.query_one('#dream-dismiss').display and str(screen.query_one('#dream-forget', Button).label) == 'Forget all receipts'
        assert await pilot.click('#dream-forget')
        assert store.view(scope).enabled and store.view(scope).receipt_count == 0 and not screen.query_one('#dream-forget').display
        assert await pilot.click('#dream-close')
        assert app.editor.has_focus and app.editor.text == 'select 9 as a_private_value'
        assert len(session.history) == 10 and session.ai_usage()['utility']['requests'] == 0


@async_test
async def test_guide_theme_privacy_and_nested_cancel_survive_restart(tmp_path, parquet_source):
    sources = {parquet_source.id: parquet_source}
    session = Session(sources, data_dir=tmp_path / 'state')
    app = DataPugApp(session, start_setup=True)
    attrs = {'ai-sample-data': 'ai_allow_sample_data', 'ai-schema-refreshes': 'ai_allow_schema_refreshes',
             'ai-test-queries': 'ai_test_queries', 'ai-query-execution': 'ai_allow_query_execution',
             'ai-auto-accept': 'ai_auto_accept', 'ai-completion': 'ai_completion'}
    initial = {action: getattr(session, attr) for action, attr in attrs.items()}
    async with app.run_test(size=(124, 44)) as pilot:
        guide = app.screen
        await activate(app, pilot, '#guide-next')
        await activate(app, pilot, '#guide-page-name')
        app.screen.query_one(Input).value = 'discard this title'
        await activate(app, pilot, '#guide-name-cancel')
        assert app.screen is guide and all(p['title'] != 'discard this title' for p in session.workspace['pages'])
        await activate(app, pilot, '#guide-theme')
        settings = app.screen
        assert settings.menu == 'theme'
        sidebar = settings.query_one('#settings-sidebar', OptionList)
        sidebar.focus()
        await pilot.press('right')
        menu = settings.query_one('#settings-menu', OptionList)
        index, choice = next((i, r.value) for i, r in enumerate(settings.rows) if r.value != app.theme)
        menu.highlighted = index
        await pilot.press('enter')
        assert app.theme == choice
        await pilot.press('left', 'escape')
        assert app.screen is guide and guide.query_one('#guide-theme').has_focus
        for _ in range(3):
            await activate(app, pilot, '#guide-next')
        await activate(app, pilot, '#guide-ai-permissions')
        settings = app.screen
        assert settings.menu == 'ai_permissions'
        menu = settings.query_one('#settings-menu', OptionList)
        menu.focus()
        perm_attrs = {'ai-sample-data': 'ai_allow_sample_data', 'ai-schema-refreshes': 'ai_allow_schema_refreshes',
                      'ai-test-queries': 'ai_test_queries', 'ai-query-execution': 'ai_allow_query_execution'}
        for action, attr in perm_attrs.items():
            menu.highlighted = next(i for i, r in enumerate(settings.rows) if r.action == action)
            await pilot.press('enter')
            assert getattr(session, attr) is not initial[action]
        # Switch to Assistance & Skills for auto-accept and inline completion
        sidebar = settings.query_one('#settings-sidebar', OptionList)
        sidebar.focus()
        sidebar.highlighted = sidebar.get_option_index('ai_assistance')
        await pilot.press('right')
        for action, attr in {'ai-auto-accept': 'ai_auto_accept', 'ai-completion': 'ai_completion'}.items():
            menu.highlighted = next(i for i, r in enumerate(settings.rows) if r.action == action)
            await pilot.press('enter')
            assert getattr(session, attr) is not initial[action]
        # Switch to Usage — read-only usage rows must not toggle a permission or start a request.
        sidebar.focus()
        sidebar.highlighted = sidebar.get_option_index('ai_usage')
        await pilot.press('right')
        menu.highlighted = next(i for i, r in enumerate(settings.rows) if not r.action)
        await pilot.press('enter', 'f5')
        assert app.screen is settings and not session.history
        await pilot.press('left', 'escape')
        assert app.screen is guide and guide.query_one('#guide-ai-permissions').has_focus
        await pilot.press('escape')
        assert app.editor.has_focus
    restored = Session(sources, data_dir=tmp_path / 'state')
    assert restored.theme == choice and all(getattr(restored, attr) is not initial[action] for action, attr in attrs.items())
    assert not restored.ai_config.model and not restored.history


@async_test
async def test_default_chat_header_and_provider_setup_preserve_both_drafts(tmp_path, credential_backend):
    root = project(tmp_path)
    path = 'models/orders.sql'
    put(root, path, 'select 1 as id\n')
    session = Session(dbt_root=root, data_dir=tmp_path / 'state')
    app = DataPugApp(session)
    async with app.run_test(size=(144, 26)) as pilot:
        app.open_dbt_file(str(root), path)
        await app.workers.wait_for_complete()
        sql = 'select 7 as order_id'
        app.editor.load_text(sql)
        await pilot.press('ctrl+j')
        panel = app.ai_panel
        composer = panel.query_one('#ai-input', TextArea)
        picker = panel.query_one('#ai-model-pick', Button)
        header = panel.query_one('#ai-target', Static)
        assert composer.has_focus and 'orders.sql' in str(header.content)
        assert app.query_one('#conversation-tabs').region.height == 0
        for control in (picker, panel.query_one('#conversation-new'), panel.query_one('#ai-more')):
            assert control.region.y == header.region.y and app.get_widget_at(*control.region.center)[0] is control
        assert panel.query_one('#ai-tier').region.height == 1 and not panel.query_one('#ai-status').display
        assert not panel.query_one('#ai-cancel').display and not panel.query_one('#ai-apply').display
        assert panel.query_one('#ai-evidence').is_on_screen and panel.query_one('#ai-send').is_on_screen
        question = 'Why are orders duplicated?'
        composer.load_text(question)
        await pilot.press('enter')
        assert 'Nothing sent' in visible_text(panel, 'ai-status')
        assert await pilot.click(picker)
        await pilot.press('escape')
        assert composer.text == question and app.editor.text == sql and not session.active_ai_provider
        await activate(app, pilot, '#ai-model-pick')
        app.screen.query_one('#ai-provider-name', Input).value = 'Local'
        app.screen.query_one('#ai-base-url', Input).value = 'http://127.0.0.1:8080/v1'
        app.screen.query_one('#ai-model', Input).value = 'small'
        await activate(app, pilot, '#ai-settings-save')
        assert 'Local' in str(picker.label) and 'small' in str(picker.label)
        assert not panel.query_one('#ai-status').display and composer.text == question and app.editor.text == sql
        assert not panel.messages and not session.history and not app.runs.records
        assert await pilot.click('#ai-more')
        assert path in str(app.screen.query_one(Static).content)
        await pilot.press('escape')
        composer.focus()
        await pilot.press('escape')
        assert app.editor.has_focus and app.editor.text == sql


@async_test
async def test_new_chat_and_permanent_history_delete_do_not_delete_the_open_page(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(159, 55)) as pilot:
        sql = "select 'only SQL'"
        app.editor.load_text(sql)
        await pilot.press('ctrl+j')
        composer = app.ai_panel.query_one('#ai-input', TextArea)
        first = app.ai_panel.chat.id
        composer.focus()
        await pilot.press('ctrl+enter')
        assert 'Enter a question' in visible_text(app.ai_panel, 'ai-status') and app.ai_panel.chat.id == first
        await pilot.press('A', 'shift+enter', 'B')
        assert composer.text == 'A\nB'
        assert await pilot.click('#conversation-new')
        second = app.ai_panel.chat.id
        assert second != first and not composer.text and app.session.load_chats()[first]['input'] == 'A\nB'
        composer.load_text('second draft')
        assert await pilot.click('#ai-more')
        assert await pilot.click('#ai-history')
        history = app.screen
        items = history.query_one('#conversation-history-list', OptionList)
        items.highlighted = items.get_option_index(first)
        assert await pilot.click('#conversation-history-back')
        assert app.ai_panel.chat.id == second and composer.text == 'second draft'
        assert await pilot.click('#ai-more')
        assert await pilot.click('#ai-history')
        history = app.screen
        items = history.query_one('#conversation-history-list', OptionList)
        items.highlighted = items.get_option_index(first)
        assert await pilot.click('#conversation-history-delete')
        assert [o.id for o in items.options] == [second] and first not in app.session.load_chats()
        await pilot.press('escape')
        assert composer.text == 'second draft' and app.editor.text == sql and not app.session.history
        await pilot.press('alt+3')
        runs = app.runs_panel
        assert visible_text(runs, 'runs-summary') == 'No runs in this project.'
        assert runs.query_one('#runs-selection', Button).disabled
        assert all(not runs.query_one('#runs-' + action).display for action in ('rerun', 'investigate', 'cancel'))
        await pilot.press('ctrl+r')
        assert app.runs.records == [] and not app.runs.busy and not app.session.history
        assert await pilot.click('#sidebar-conversations')
        assert app.ai_panel.is_on_screen and composer.text == 'second draft' and app.editor.text == sql


@async_test
async def test_evidence_plans_need_separate_approval_and_stale_files_disable_validation(tmp_path, monkeypatch):
    run, result, _, settings = report(tmp_path)
    node = result.nodes[1]
    model, = fixture_models(run, node)
    captured = []
    def reply(request):
        captured.append(json.loads(request.content))
        return stream_response(completed(json.dumps({**example(), 'given': []})))
    monkeypatch.setattr(client, 'create_client', lambda _cfg: httpx.AsyncClient(transport=httpx.MockTransport(reply)))
    session = Session(dbt_root=run.root, data_dir=tmp_path / 'state')
    session.update_settings(ai=CONFIG)
    app = DataPugApp(session)
    async with app.run_test(size=(155, 60)) as pilot:
        app.open_dbt_file(str(run.root), model.model_path)
        await app.workers.wait_for_complete()
        review = RegressionScreen(run, node, settings, lambda: session.dbt_project_dir == str(run.root))
        await app.push_screen(review)
        await until(pilot, lambda: not review.query_one('#regression-send', Button).disabled)
        assert all(review.query_one('#regression-' + k, Button).disabled for k in ('apply','test','build','compile'))
        assert await pilot.click('#regression-attach')
        preview = app.screen
        assert isinstance(preview, AttachmentScreen) and preview.query_one(TextArea).text == review.preview
        assert not captured and KEY not in review.preview
        assert await pilot.click('#evidence-close')
        assert app.screen is review and app.ai_panel.chat is None
        assert await pilot.click('#regression-send')
        await app.workers.wait_for_complete()
        assert len(captured) == 1 and not captured[0].get('tools') and captured[0]['messages'][-1]['content'] == review.preview
        assert not (run.root / model.path).exists() and '+unit_tests:' in review.query_one('#regression-diff', TextArea).text
        assert await pilot.click('#regression-apply')
        fixture = run.root / model.path
        assert yaml.safe_load(fixture.read_text(encoding='utf8'))['unit_tests'][0]['model'] == 'orders'
        artifacts = {p.name: p.read_bytes() for p in run.artifact_dir.iterdir() if p.is_file()}
        for command in ('build', 'compile', 'test'):
            assert await pilot.click('#regression-' + command)
            assert str(app.screen.query_one('#dbt-run-start', Button).label) == 'Approve ' + command
            assert command + ': planned' in visible_text(review, 'regression-receipts')
            await pilot.press('escape')
            assert app.screen is review and command + ': not run' in visible_text(review, 'regression-receipts')
        fixture.write_text('# changed outside DataPug\n', encoding='utf8')
        await until(pilot, lambda: review.query_one('#regression-build', Button).disabled)
        assert all(command + ': stale' in visible_text(review, 'regression-receipts') for command in ('compile','build','test'))
        assert {p.name: p.read_bytes() for p in run.artifact_dir.iterdir() if p.is_file()} == artifacts
        assert not session.history and not app.runs.records and len(captured) == 1
        assert await pilot.click('#evidence-close')
        assert app.screen is not review


@pytest.mark.parametrize('authorized', [False, True])
@async_test
async def test_chat_apply_counts_only_remaining_files_and_warns_before_hooks(tmp_path, authorized):
    home = project(tmp_path)
    path, companion = 'models/orders.sql', 'models/schema.yml'
    model = put(home, path, 'select 1 as id\n')
    schema = put(home, companion, 'version: 2\nmodels: []\n')
    turn = script_steps([
        ('write_file', {'path': path, 'content': 'select 2 as id\n'}),
        ('write_file', {'path': companion, 'content': 'version: 2\nmodels:\n  - name: orders\n'}),
    ])
    app = project_app(tmp_path, home, turn, auto_accept=False)
    app.session.update_settings(ai_post_hooks=('compile', 'test'), ai_dbt_hooks_authorized=authorized)
    async with app.run_test(size=(145, 50)) as pilot:
        app.open_dbt_file(str(home), path)
        await send_chat(app, pilot, 'Update the model and its properties')
        panel = app.ai_panel
        apply = panel.query_one('#ai-apply', Button)
        assert 'Review 2 proposed files' in visible_text(panel, 'ai-review-heading')
        assert 'Not written' in visible_text(panel, 'ai-review-heading')
        assert apply.is_on_screen and str(apply.label) == 'Apply remaining 2 files'
        assert model.read_text() == 'select 1 as id\n'
        hooks = panel.query_one('#ai-hooks', Static)
        assert hooks.display is authorized
        if authorized:
            assert 'Authorized dbt hooks' in str(hooks.content) and 'compile → test' in str(hooks.content)
        files = panel.query_one('#ai-review-files', OptionList)
        files.highlighted = files.get_option_index(path)
        files.focus()
        await pilot.press('enter')
        assert app.editor.pending_patch is not None
        # A queued bundle click must not apply a narrower, newly displayed scope.
        apply.press()
        app.pending_edits.apply(app.editor.pending_patch)
        await pilot.pause()
        assert model.read_text() == 'select 2 as id\n' and schema.read_text() == 'version: 2\nmodels: []\n'
        assert [o.id for o in files.options] == [companion]
        assert 'Review 1 proposed file' in visible_text(panel, 'ai-review-heading')
        assert str(apply.label) == 'Apply 1 file' and hooks.display is authorized
        schema.write_text('version: 2\n# manual change\n', encoding='utf8')
        assert await pilot.click(apply)
        assert apply.disabled and panel.chat.validation_error
        assert '# manual change' in schema.read_text() and model.read_text() == 'select 2 as id\n'
        assert not app.session.history and not app.runs.records


@pytest.mark.parametrize('how', ['option', 'other-enter', 'other-button'])
@async_test
async def test_clarification_gestures_send_only_the_selected_answer(parquet_source, monkeypatch, how):
    session = Session({parquet_source.id: parquet_source})
    session.update_settings(ai=CONFIG, ai_test_queries=False)
    received = []

    async def turn(transport, frame):
        pid = str(frame.get('id') or '')
        reply = await transport.ask_ui(
            'select',
            title='Clarification',
            message='Which population?',
            approval=False,
            options=[{'value': 'All', 'label': 'All'}, {'value': 'Active', 'label': 'Active'}],
        )
        received.append(reply)
        await transport.emit_text('Selection recorded.')
        await transport.finish_turn(pid, status='completed', settled=True)

    install_omp(session, turn, config=None)
    app = DataPugApp(session)
    async with app.run_test(size=(159, 60)) as pilot:
        sql = 'SELECT 209'
        app.editor.load_text(sql)
        await pilot.press('ctrl+j')
        panel = app.ai_panel
        field = panel.query_one('#ai-input', TextArea)
        field.load_text('Describe the intended population.')
        assert await pilot.click('#ai-send')
        options = panel.query_one('#ai-question-options', OptionList)
        await until(pilot, lambda: options.has_focus)
        assert visible_text(panel, 'ai-question-text') == 'Which population?'
        assert not field.display and not panel.query_one('#ai-send').display
        assert panel.query_one('#ai-cancel').is_on_screen
        field.load_text('Keep this draft for later')
        chat = panel.chat
        await pilot.press('ctrl+enter', 'ctrl+n')
        assert options.has_focus and not received and panel.chat is chat
        submit = panel.query_one('#ai-question-submit', Button)
        if how == 'option':
            await pilot.press('home', 'down', 'enter')
            expected = 'Active'
        else:
            await pilot.press('end', 'enter')
            other = panel.query_one('#ai-question-other', Input)
            assert other.has_focus and submit.disabled
            await pilot.press('space', 'enter')
            assert submit.disabled and not received and other.has_focus
            await pilot.press(*'Archived')
            assert not submit.disabled
            if how == 'other-button':
                await pilot.press('tab')
                assert submit.has_focus
                assert await pilot.click(submit)
            else:
                await pilot.press('enter')
            expected = 'Archived'
        await finish_chat(app, pilot)
        assert len(received) == 1 and received[0].get('value') == expected
        assert not panel.query_one('#ai-question').display and 'Selection recorded.' in visible_text(panel, 'ai-transcript')
        assert field.display and field.text == 'Keep this draft for later'
        assert not panel.query_one('#ai-cancel').display
        assert app.editor.text == sql and not session.history


@async_test
async def test_shortcut_record_default_and_cancel_have_distinct_persistence(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    session.update_settings(completion_keys={'completion_accept': 'ctrl+g'})
    app = DataPugApp(session)
    async with app.run_test(size=(139, 48)) as pilot:
        await pilot.press('ctrl+comma')
        settings = app.screen
        sidebar = settings.query_one('#settings-sidebar', OptionList)
        sidebar.highlighted = sidebar.get_option_index('keys')
        await pilot.press('right')
        rows = settings.query_one('#settings-menu', OptionList)
        rows.highlighted = next(i for i,r in enumerate(settings.rows) if r.value == 'completion_accept')
        await pilot.press('enter', 'ctrl+p')
        form = app.screen
        assert 'command palette' in visible_text(form, 'completion-key-error') and form.query_one('#completion-key-save', Button).disabled
        assert await pilot.click('#completion-key-record')
        await pilot.press('ctrl+y')
        assert not form.query_one('#completion-key-save', Button).disabled
        assert await pilot.click('#completion-key-default')
        assert 'Tab' in visible_text(form, 'completion-key-choice')
        assert await pilot.click('#completion-key-cancel')
        assert rows.has_focus and session.completion_keys['completion_accept'] == 'ctrl+g'
        await pilot.press('enter')
        assert await pilot.click('#completion-key-default')
        assert await pilot.click('#completion-key-save')
        await pilot.press('escape', 'escape')
        await pilot.press(*'SEL', 'ctrl+space', 'tab')
        assert app.editor.text == 'SELECT ' and app.editor.cursor_location == (0, 7) and not session.history
        assert Session().completion_keys['completion_accept'] == 'tab'


@async_test
async def test_runs_shortcut_repeats_a_failed_invocation_but_not_reopened_history(tmp_path, monkeypatch):
    root = project(tmp_path, extra={'profile': 'demo', 'version': '1.0.0', 'config-version': 2})
    put(root, 'profiles.yml', 'demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, host: 127.0.0.1, port: 1, user: unused, pass: unused, dbname: demo, schema: local, threads: 1}\n')
    monkeypatch.setenv('DBT_POPULATE_CACHE', 'false')
    # A parse-time dbt failure is repeatable and never attempts a connection.
    sql = "{{ exceptions.raise_compiler_error('invalid local model') }}\nselect 1\n"
    path = put(root, 'models/orders.sql', sql)
    state = tmp_path / 'state'
    app = DataPugApp(Session(dbt_root=root, data_dir=state))
    async with app.run_test(size=(138, 48)) as pilot:
        app.open_dbt_file(str(root), 'models/orders.sql')
        await app.workers.wait_for_complete()
        await select_model_command(app, pilot, 'run')
        await app.workers.wait_for_complete()
        first, = app.runs.records
        assert first.status == 'failed' and first.file == 'models/orders.sql'
        repeat = app.runs_panel.query_one('#runs-rerun', Button)
        repeat.focus()
        await pilot.pause()
        assert repeat.has_focus and repeat.is_on_screen
        await pilot.press('ctrl+r')
        await app.workers.wait_for_complete()
        second, prior = app.runs.records
        assert prior.id == first.id != second.id and (second.file, second.status, second.exit_code) == (first.file, 'failed', first.exit_code)
        assert not app.session.history and path.read_text(encoding='utf8') == sql
    reopened = DataPugApp(Session(dbt_root=root, data_dir=state))
    async with reopened.run_test(size=(138, 48)) as pilot:
        await pilot.press('alt+3')
        await reopened.workers.wait_for_complete()
        panel = reopened.runs_panel
        panel.query_one('#runs-selection', Button).focus()
        await pilot.pause()
        assert panel.has_focus_within and not panel.query_one('#runs-rerun').display
        await pilot.press('ctrl+r')
        assert [r.id for r in reopened.runs.records] == [second.id, first.id] and not reopened.runs.busy
        assert not reopened.session.history and path.read_text(encoding='utf8') == sql


@async_test
async def test_settings_provider_rows_focus_the_selected_field_without_committing(tmp_path, parquet_source):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state')
    session.save_ai_provider('Existing', CONFIG, remember=False)
    app = DataPugApp(session)
    async with app.run_test(size=(135, 48)) as pilot:
        await pilot.press('ctrl+comma')
        settings = app.screen
        sidebar = settings.query_one('#settings-sidebar', OptionList)
        sidebar.highlighted = sidebar.get_option_index('ai_providers')
        await pilot.press('right')
        menu = settings.query_one('#settings-menu', OptionList)
        fields = ('provider', 'base-url', 'model', 'effort', 'request-usage', 'api-key',
                  'headers', 'attempts', 'timeout')
        for name in fields:
            field_id = 'ai-' + name
            menu.highlighted = next(i for i,r in enumerate(settings.rows) if r.value == field_id)
            await pilot.press('enter')
            form = app.screen
            assert form is not settings and form.query_one('#' + field_id).has_focus, name
            form.query_one('#ai-api-key', Input).value = 'must-not-commit'
            await pilot.press('escape')
            assert app.screen is settings and menu.has_focus and session.ai_config == CONFIG
        assert not session.history and 'must-not-commit' not in session.settings_path.read_text(encoding='utf8')
