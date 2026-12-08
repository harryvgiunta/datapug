"""Inline approvals act on the reviewed file and never execute its draft."""
import asyncio
import codecs
import json

import pytest
from textual.widgets import Button, OptionList

from datapug.ai import client
from datapug.line_patch import LinePatch
from datapug.tui.app import DataPugApp
from datapug.tui.pending_edits import FileReviewBar, NewFileReview
from datapug.tui.session import Session
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_ai_yaml import project_app, provider, send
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
    reply = f'```sql\n{final}```\n```json\n' + json.dumps({'kind': 'dbt', 'edit_model': True,
                                                           'description': 'Reviewed order fields'}) + '\n```'
    provider(monkeypatch, lambda *_: stream_response(completed(reply)))

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=False)
        async with app.run_test(size=(158, 64)) as pilot:
            app.open_dbt_file(str(home), path)
            await send(app, pilot, 'Update the orders model and its description')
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


def test_native_header_after_partial_apply_does_not_follow_changed_page(tmp_path, parquet_source, monkeypatch):
    before = 'select 1 as n;\n-- unchanged\nselect 2 as n;\n-- unchanged\nselect 3 as n;'
    after = before.replace('1 as n', '10 as n').replace('2 as n', '20 as n').replace('3 as n', '30 as n')
    provider(monkeypatch, lambda *_: stream_response(completed(f'```sql\n{after}\n```')))

    async def scenario():
        session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state')
        session.update_settings(ai=client.AIConfig('https://provider.invalid/v1', 'test'), ai_auto_accept=False,
                                ai_test_queries=False)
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
    reply = f'```sql\n{check}```\n```json\n{{"kind":"dbt","tests":["nonnegative_orders"]}}\n```'
    provider(monkeypatch, lambda *_: stream_response(completed(reply)))

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=False)
        async with app.run_test(size=(150, 58)) as pilot:
            app.open_dbt_file(str(home), path)
            await send(app, pilot, 'Add a nonnegative orders test')
            chat = app.ai_panel.chat
            assert chat is not None
            await open_review_path(app, pilot, test_path)
            assert isinstance(app.screen, NewFileReview) and not (home / test_path).exists()
            assert await pilot.click(app.screen.query_one('#apply-file', Button))
            await pilot.pause()
            assert (home / test_path).read_text() == check, chat.status_text
            assert app._dbt_file and app._dbt_file['path'] == test_path and app.editor.text == check
            assert original.read_text() == 'select 1 as n\n' and chat.proposal is None
            assert not app.query_one(FileReviewBar).display and not app.session.history
    asyncio.run(scenario())
