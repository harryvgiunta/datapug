"""Inline approvals act on the reviewed file and never execute its draft."""
import asyncio
import codecs
import json

import pytest
from textual.widgets import Button, OptionList, TextArea

from datapug.ai import client
from datapug.line_patch import LinePatch
from datapug.tui.app import DataPugApp
from datapug.tui.diff_view import OrphanedReviewScreen
from datapug.tui.pending_edits import FileReviewBar, NewFileReview
from datapug.tui.session import Session
from tests.omp_test_support import finish_chat, install_omp, project_app, script_steps, send_chat as send
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_pending_editor import cell, frame


@pytest.mark.parametrize('order', [(0, 1, 2), (2, 0, 1), (1, 2, 0)])
def test_selective_splices_preserve_exact_text_and_duplicate_context(order):
    parts = ['-- first\r\n', 'select 1;\n', '-- tail']
    changes = ['', 'select 2;\r\nselect 3;\n', '-- tail\n']
    separator = '-- same\r\n' * 3
    final = separator.join(changes)
    patch = LinePatch.between(separator.join(parts), final)
    pending = [0, 1, 2]
    for which in order:
        hunk = patch.hunks[pending.index(which)]
        patch = patch.accept(hunk)
        parts[which] = changes[which]
        pending.remove(which)
        assert patch.before == separator.join(parts) and patch.after == final
        with pytest.raises(ValueError):
            patch.accept(hunk)
    assert not patch.hunks


async def apply_area(pilot, editor, number):
    y = next(y for y, row in enumerate(frame(editor)) if f'Change {number}/' in row)
    assert await pilot.click(editor, offset=cell(editor, y))
    await pilot.pause()


async def open_review_path(app, pilot, path):
    files = app.query_one('#ai-review-files', OptionList)
    files.highlighted = files.get_option_index(path)
    files.focus()
    await pilot.press('enter')
    await pilot.pause()


@pytest.mark.parametrize('conflict', [False, True], ids=['apply-remainder', 'external-edit'])
def test_dbt_hunks_rebase_file_only_header_and_companion_navigation(tmp_path, monkeypatch, conflict):
    home = project(tmp_path)
    path = 'models/orders.sql'
    sql = 'select\n    1 as a,\n    2 as b,\n    3 as c\nfrom orders\n-- obsolete\n-- note\n'
    prefix = '-- reviewed\n-- projection\n'
    final = (prefix + sql).replace('2 as b', '20 as b').replace('-- obsolete\n', '')
    model = put(home, path, sql)
    def on_disk(text):
        return codecs.BOM_UTF8 + text.replace('\n', '\r\n').encode()
    model.write_bytes(on_disk(sql))
    yml = 'models/properties.yml'
    properties = 'version: 2\nmodels:\n  - name: orders\n    description: Before\n'
    meta = put(home, yml, properties)
    turn = script_steps(
        [
            ("write_file", {"path": path, "content": final}),
            ("edit_file", {"path": yml, "old_text": "description: Before", "new_text": "description: Reviewed order fields"}),
        ],
        reply="Updated orders model and properties.",
    )

    async def scenario():
        app = project_app(tmp_path, home, turn, auto_accept=False)
        async with app.run_test(size=(158, 64)) as pilot:
            app.open_dbt_file(str(home), path)
            await send(app, pilot, 'Update the orders model and its description')
            # The first diagnostic pass can move the hunk row between pointer down and up.
            await feedback_ready(app, pilot)
            editor, chat = app.editor, app.ai_panel.chat
            header = app.query_one(FileReviewBar)
            assert chat is not None
            assert header.is_on_screen and editor.pending_patch and len(editor.pending_patch.hunks) == 3, chat.status_text
            assert not app.query_one('#ai-proposal').display
            assert any('−    2 as b,' in row for row in frame(editor))
            assert any('+    20 as b,' in row for row in frame(editor))
            assert model.read_bytes() == on_disk(sql) and meta.read_text() == properties
            original = chat.file_patches()[path]
            await apply_area(pilot, editor, 1)
            assert model.read_bytes() == on_disk(prefix + sql), chat.status_text
            if conflict:
                external = on_disk('-- external\n' + sql)
                model.write_bytes(external)
                assert await pilot.click(header.query_one(Button))
                await pilot.pause()
                assert model.read_bytes() == external and meta.read_text() == properties
                assert chat.status == 'error' and chat.validation_error and not header.display
                return
            assert not app.ai_chats.apply(chat, app.ai_panel, path=path, patch=original, hunk=original.hunks[0])
            await apply_area(pilot, editor, 2)  # the deletion is now two real rows lower
            assert model.read_bytes() == on_disk((prefix + sql).replace('-- obsolete\n', ''))
            assert await pilot.click(header.query_one(Button))
            await pilot.pause()
            assert model.read_bytes() == on_disk(final) and meta.read_text() == properties
            assert not header.display and not editor.pending_patch and not any('Apply' in row for row in frame(editor))
            assert set(chat.file_patches()) == {yml}
            await open_review_path(app, pilot, yml)
            assert app._dbt_file and app._dbt_file['path'] == yml and header.is_on_screen
            assert await pilot.click(header.query_one(Button))
            await pilot.pause()
            assert 'Reviewed order fields' in meta.read_text() and editor.text == meta.read_text()
            assert app.session.ai_usage()['chat']['accepts'] == 1
            assert chat.proposal is None and not header.display and not editor.pending_patch
            assert not app.session.history
    asyncio.run(scenario())


def test_workspace_and_new_model_reviews_never_share_clicks_or_publication_baselines(tmp_path):
    home = project(tmp_path)
    context = 'models/context.sql'
    put(home, context, 'select 0 as n\n')
    path = 'models/orders.sql'
    before, first, second = (f'select {n} as n\n' for n in (1, 10, 20))
    model = put(home, path, before)
    turns = iter((first, second))

    async def turn(transport, frame):
        await script_steps([('write_file', {'path': path, 'content': next(turns)})])(transport, frame)

    async def scenario():
        app = project_app(tmp_path, home, turn, auto_accept=False)
        async with app.run_test(size=(158, 64)) as pilot:
            app.open_dbt_file(str(home), context)
            await send(app, pilot, 'Update orders from the workspace')
            workspace = app.ai_panel.chat
            assert workspace is not None and workspace.proposal
            await open_review_path(app, pilot, path)
            old = workspace.file_patches()[path]
            assert app.editor.pending_patch is old and old.after == first

            app.start_dbt_model_chat(None)
            await pilot.pause()
            assert not app.editor.pending_patch and not app.query_one(FileReviewBar).display
            app.ai_panel.query_one('#ai-input', TextArea).load_text('Update orders for the new model')
            app.ai_panel.action_send()
            await finish_chat(app, pilot)
            new_model = app.ai_panel.chat
            assert new_model is not None and new_model.model_folder == '' and new_model.proposal
            assert workspace.selected and new_model.selected
            fresh = new_model.file_patches()[path]
            assert app.editor.pending_patch is fresh and fresh.after == second
            assert not app.ai_chats.apply(workspace, app.ai_panel, path=path, patch=old)
            app.pending_edits.apply(old, old.hunks[0])
            assert model.read_text() == before

            # A file change is not a chat switch. Review returns with this file.
            app.open_dbt_file(str(home), context)
            assert not app.editor.pending_patch
            app.open_dbt_file(str(home), path)
            await pilot.pause()
            assert app.editor.pending_patch is fresh

            # Queue both kinds of Apply, then switch chats before either dispatches.
            assert await pilot.click('#proposal-group')
            app.query_one('#apply-file', Button).press()
            app.query_one('#ai-apply', Button).press()
            app.open_ai_chat(workspace.id)
            await pilot.pause()
            assert model.read_text() == before and app.editor.pending_patch is old
            assert await pilot.click('#proposal-group')
            assert await pilot.click('#apply-file')
            await pilot.pause()
            assert model.read_text() == first and workspace.proposal is None
            assert new_model.context is not None
            draft = new_model.proposal.dbt_drafts[0]
            assert new_model.context.publication_draft(draft).before.text == before

            # The model chat still targets the project, not this page. Only its
            # independent disk baseline prevents overwriting the workspace edit.
            app.open_ai_chat(new_model.id)
            await pilot.pause()
            assert not app.editor.pending_patch
            assert await pilot.click('#ai-apply')
            await pilot.pause()
            assert new_model.validation_error and model.read_text() == first
            assert app.session.ai_usage()['chat']['accepts'] == 1 and not app.session.history

    asyncio.run(scenario())


def test_native_header_after_partial_apply_does_not_follow_changed_page(tmp_path, parquet_source, monkeypatch):
    before = 'select 1 as n;\n-- unchanged\nselect 2 as n;\n-- unchanged\nselect 3 as n;'
    after = before.replace('1 as n', '10 as n').replace('2 as n', '20 as n').replace('3 as n', '30 as n')

    async def scenario():
        session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state')
        session.update_settings(ai=client.AIConfig('https://provider.invalid/v1', 'test'), ai_auto_accept=False,
                                ai_test_queries=False)
        install_omp(session, script_steps([("stage_sql_page", {"sql": after})], reply="Updated constants."), config=None)
        app = DataPugApp(session)
        async with app.run_test(size=(150, 58)) as pilot:
            app.editor.load_text(before)
            await send(app, pilot, 'Update the constants without running the queries')
            page = app._document_identity
            header = app.query_one(FileReviewBar)
            chat = app.ai_panel.chat
            assert chat is not None
            assert header.is_on_screen, chat.status_text
            chat_id = chat.id
            app.ai_panel.action_close()
            await pilot.pause()  # Closing the sidebar moves the editor before its next click.
            await apply_area(pilot, app.editor, 2)
            partial = before.replace('2 as n', '20 as n')
            assert app.editor.text == partial
            old = app.editor.pending_patch
            assert old is not None
            app.action_new_query()
            assert not header.display
            app.pending_edits.apply(old)
            assert not app.editor.text and session.ai_usage()['chat']['accepts'] == 1
            app.open_page(page)
            assert app.editor.text == partial and header.is_on_screen
            app.editor.insert('-- manual\n', (0, 0))
            await pilot.pause()
            assert not header.display and not app.editor.pending_patch
            assert not app.ai_chats.apply(chat, app.ai_panel, patch=old) and app.editor.text.startswith('-- manual')
            app.editor.action_undo()
            await pilot.pause()
            assert header.is_on_screen
            assert await pilot.click('#proposal-group')
            assert await pilot.click('#apply-file')
            await pilot.pause()
            assert app.editor.text == after and not header.display and not app.editor.pending_patch
            assert app.ai_chats.chats[chat_id].proposal is None and not session.history
            app.editor.action_undo()
            assert app.editor.text == partial
    asyncio.run(scenario())


def test_new_file_applies_only_from_its_review(tmp_path, monkeypatch):
    home = project(tmp_path)
    path = 'models/orders.sql'
    original = put(home, path, 'select 1 as n\n')
    test_path = 'tests/nonnegative_orders.sql'
    check = "select * from {{ ref('orders') }} where n < 0\n"
    turn = script_steps(
        [("write_file", {"path": test_path, "content": check, "create_only": True})],
        reply="Added nonnegative orders test.",
    )

    async def scenario():
        app = project_app(tmp_path, home, turn, auto_accept=False)
        async with app.run_test(size=(150, 58)) as pilot:
            app.open_dbt_file(str(home), path)
            await send(app, pilot, 'Add a nonnegative orders test')
            chat = app.ai_panel.chat
            assert chat is not None
            await open_review_path(app, pilot, test_path)
            assert isinstance(app.screen, NewFileReview) and not (home / test_path).exists()
            assert await pilot.click('#proposal-group')
            assert await pilot.click(app.screen.query_one('#apply-file', Button))
            await pilot.pause()
            assert (home / test_path).read_text() == check, chat.status_text
            assert app._dbt_file and app._dbt_file['path'] == test_path and app.editor.text == check
            assert original.read_text() == 'select 1 as n\n' and chat.proposal is None
            assert not app.query_one(FileReviewBar).display and not app.session.history
    asyncio.run(scenario())


@pytest.mark.parametrize('state', ['pending', 'one-hunk', 'one-file', 'legacy', 'changed', 'corrupt', 'revoked'])
def test_project_restart_recovers_only_outstanding_review(tmp_path, state):
    home = project(tmp_path)
    path = 'models/orders.sql'
    before = 'select\n    1 as a,\n    2 as b,\n    3 as c\n'
    partial = before.replace('1 as', '10 as')
    final = partial.replace('3 as', '30 as')
    model = put(home, path, before)
    companion = 'tests/orders_check.sql'
    check = "select * from {{ ref('orders') }} where a < 0\n"
    turn = script_steps([
        ('write_file', {'path': path, 'content': final}),
        ('write_file', {'path': companion, 'content': check, 'create_only': True}),
    ])

    async def scenario():
        app = project_app(tmp_path, home, turn, auto_accept=False)
        async with app.run_test(size=(158, 64)) as pilot:
            app.open_dbt_file(str(home), path)
            await send(app, pilot, 'Update the model and add a test')
            chat = app.ai_panel.chat
            assert chat is not None and app.editor.pending_patch
            checkpoint = app.ai_chats.runtime.overlay_checkpoint_path(app.session.source_key(), chat.id)
            if state == 'one-hunk':
                await apply_area(pilot, app.editor, 1)
            elif state == 'one-file':
                assert await pilot.click('#proposal-group')
                assert await pilot.click('#apply-file')
                await pilot.pause()

        session = Session(data_dir=tmp_path / 'app-state', dbt_root=home)
        session.omp_transport_factory = lambda *a: pytest.fail('Review recovery must not start OMP')
        session.update_settings(ai_auto_accept=True)
        if state == 'legacy':
            # Previous releases persisted the file baselines, but no chat reference or page identity.
            saved = session.load_chat(chat.id)
            saved.pop('review_digest')
            session.save_chat(chat.id, saved)
            data = json.loads(checkpoint.read_bytes())
            data.pop('review')
            checkpoint.write_text(json.dumps(data), encoding='utf-8')
        elif state == 'changed':
            model.write_text('select 42\n', encoding='utf-8')
        elif state == 'corrupt':
            checkpoint.write_bytes(b'{')
        elif state == 'revoked':
            session.set_ai_execution_mode('sandbox')

        resumed = DataPugApp(session)
        async with resumed.run_test(size=(158, 64)) as pilot:
            await resumed.workers.wait_for_complete()
            await pilot.pause()
            if state in ('one-hunk', 'one-file'):
                assert isinstance(resumed.screen, OrphanedReviewScreen)
                assert await pilot.click('#orphan-resume')
                await pilot.pause()
            restored = resumed.ai_panel.chat
            assert restored is not None and restored.id == chat.id and restored.worker is None
            assert not (home / companion).exists() and not session.history
            if state in ('changed', 'corrupt', 'revoked'):
                assert restored.proposal is None and not resumed.editor.pending_patch
                assert resumed.query_one('#ai-apply', Button).disabled
                assert model.read_text() == ('select 42\n' if state == 'changed' else before)
                return
            expected = {'one-hunk': partial, 'one-file': final}.get(state, before)
            assert model.read_text() == expected and resumed.editor.text == expected
            paths = {companion} if state == 'one-file' else {path, companion}
            assert set(restored.file_patches()) == paths, restored.status_text
            if state != 'one-file':
                patch = resumed.editor.pending_patch
                assert patch is not None and patch.before == expected and patch.after == final
                assert len(patch.hunks) == (1 if state == 'one-hunk' else 2)
                assert resumed.query_one(FileReviewBar).is_on_screen
            await open_review_path(resumed, pilot, companion)
            assert isinstance(resumed.screen, NewFileReview)
            assert await pilot.click('#proposal-group')
            assert await pilot.click(resumed.screen.query_one('#apply-file', Button))
            await pilot.pause()
            assert (home / companion).read_text() == check, restored.status_text
            if state != 'one-file':
                assert await pilot.click('#ai-apply')
                await pilot.pause()
            assert model.read_text() == final and restored.proposal is None, restored.status_text
            assert session.ai_usage()['chat']['accepts'] == 1 and not session.history
        reopened = DataPugApp(Session(data_dir=tmp_path / 'app-state', dbt_root=home))
        async with reopened.run_test(size=(158, 64)) as pilot:
            await reopened.workers.wait_for_complete()
            await pilot.pause()
            assert reopened.ai_chats.chats[chat.id].proposal is None

    asyncio.run(scenario())


def test_restart_restores_partial_sql_only_on_original_page(tmp_path, parquet_source):
    before = 'select 1;\n-- unchanged\nselect 2;'
    after = 'select 10;\n-- unchanged\nselect 20;'

    def new_session():
        return Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state')

    async def scenario():
        session = new_session()
        install_omp(session, script_steps([('stage_sql_page', {'sql': after})]))
        session.update_settings(ai_auto_accept=False)
        app = DataPugApp(session)
        async with app.run_test(size=(150, 58)) as pilot:
            app.editor.load_text(before)
            await send(app, pilot, 'Update both queries')
            page = app._document_identity
            await apply_area(pilot, app.editor, 1)
            partial = app.editor.text
            assert partial == before.replace('1;', '10;')
            app.action_new_query()
            app.editor.load_text(partial)  # identical text is not the same target
            await pilot.pause()
        resumed = DataPugApp(new_session())
        async with resumed.run_test(size=(150, 58)) as pilot:
            await pilot.pause()
            assert resumed._document_identity != page and not resumed.editor.pending_patch
            resumed.open_page(page)
            await pilot.pause()
            assert resumed.editor.text == partial and resumed.editor.pending_patch is not None
            assert len(resumed.editor.pending_patch.hunks) == 1
            assert await pilot.click('#proposal-group')
            assert await pilot.click('#apply-file')
            await pilot.pause()
            assert resumed.editor.text == after and not resumed.session.history
            assert resumed.session.ai_usage()['chat']['accepts'] == 1

    asyncio.run(scenario())
