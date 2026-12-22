"""HEAD-to-draft annotations never become editable TextArea content."""
import asyncio
from threading import Event

import pytest
from textual.app import App, ComposeResult
from rich.cells import cell_len
from textual.geometry import Offset

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles
from datapug.git import git_diff, inline_changes, inline_git_baseline
from datapug.tui import inline_git
from datapug.tui.inline_git import InlineGit
from datapug.tui.query_editor import QueryTextArea


class EditorApp(App):
    def compose(self) -> ComposeResult:
        yield QueryTextArea(show_line_numbers=True, placeholder="Empty draft")


def test_git_baseline_confined_to_literal_project_file(repo):
    root, git = repo
    home = root / "nested"
    home.mkdir()
    (home / "dbt_project.yml").write_bytes(b"name: sample\ntarget-path: custom\n")
    path = home / "model [2].sql"
    path.write_bytes(b"select 'head'\r\n")
    assert inline_git_baseline(str(home), path.name) is None  # Unborn branch.
    git("add", ".")
    git("commit", "-qm", "initial")
    path.write_bytes(b"select 'staged'\n")
    git("add", ".")
    path.write_bytes(b"select 'disk'\n")
    assert inline_git_baseline(str(home), path.name) == "select 'head'\r\n"
    assert inline_git_baseline(str(home), "new.sql") is None
    for other in ("../secret.sql", "profiles.yml", "custom/model.sql"):
        with pytest.raises(DbtError):
            inline_git_baseline(str(home), other)


def test_rejects_non_regular_binary_and_oversized_head_entries_without_reading_untracked(repo):
    root, git = repo
    home = str(root)
    (root / 'dbt_project.yml').write_bytes(b'name: sample\n')
    (root / 'binary.sql').write_bytes(b'private\0bytes')
    (root / 'invalid.sql').write_bytes(b'\xff')
    (root / 'large.sql').write_bytes(b'a' * (128 * 1024 + 1))
    git('add', '.')
    # Build a real Git symlink entry even on hosts without symlink privileges.
    target = root / 'target-name'
    target.write_bytes(b'../outside.sql')
    oid = git('hash-object', '-w', '--', target.name).decode().strip()
    git('update-index', '--add', '--cacheinfo', f'120000,{oid},link.sql')
    git('commit', '-qm', 'HEAD entries')
    (root / 'new.sql').write_bytes(b'\xff')
    assert inline_git_baseline(home, 'new.sql') is None
    assert inline_changes(None, 'authored\n').added == {0}
    for name, reason in [('link.sql', 'regular'), ('invalid.sql', 'UTF-8'), ('large.sql', 'limit'),
                         ('binary.sql', 'non-displayable')]:
        with pytest.raises(DbtError, match=reason):
            inline_changes(inline_git_baseline(home, name), 'valid draft')
    (root / 'binary.sql').write_bytes(b'safe disk\n')
    with pytest.raises(DbtError, match='non-displayable'):
        git_diff(DbtFiles(home), 'binary.sql', 'valid draft')


def test_no_repository_is_not_treated_as_new_file(tmp_path):
    (tmp_path / 'dbt_project.yml').write_text('name: sample\n')
    with pytest.raises(DbtError, match='Git working tree'):
        inline_git_baseline(str(tmp_path), 'model.sql')


def test_diff_uses_exact_line_terminators_and_limits():
    diff = inline_changes('a\r\nb\nc', 'a\nb\nc\n')
    assert diff.added == {0, 2} and diff.removed == {0: ('a',), 2: ('c',)}
    assert inline_changes(None, '\n\n').added == {0, 1}
    for text in ('x' * (128 * 1024 + 1), '界' * 44000, 'a\n' * 2001, 'x\x00', 'x\x1b', 'x\u202e', '\ud800'):
        with pytest.raises(DbtError):
            inline_changes('', text)


def test_repeated_lines_are_not_reported_as_wholesale_replacement():
    suffix = 'SELECT 1;\n' * 250
    patch = inline_changes('old\n' + suffix, 'new\n' + suffix)
    assert patch.added == {0} and patch.removed == {0: ('old',)}


@pytest.mark.parametrize('wrap', [False, True])
def test_unicode_deletions_and_run_error_remain_on_separate_visual_rows(wrap):
    async def run():
        app = EditorApp()
        async with app.run_test(size=(66, 17)) as pilot:
            editor = app.query_one(QueryTextArea)
            editor.soft_wrap = wrap
            # The prefix is five code points but three terminal cells.
            prefix = 'e\u0301\U0001f469\u200d\U0001f4bb'
            deleted = prefix + '\told\u00a0value'
            draft = f"SELECT '{prefix}', missing;"
            editor.load_text(draft)
            editor.focus()
            await pilot.pause()
            editor.set_inline_diff(inline_changes(deleted, draft))
            start = draft.index('missing')
            editor.mark_run_error(start, start + 7, exact=True)
            editor.reveal_run_error(move_caret=True)
            ghost, added = editor.render_line(0), editor.render_line(1)
            assert prefix + ' old\u00a0value' in ghost.text
            assert not any(s.style and s.style.underline for s in ghost)
            assert editor.cursor_location == (0, start) and editor.text == draft
            x = editor.gutter_width + cell_len(draft[:start])
            assert added.crop(x, x + 7).text == 'missing'
            assert all(s.style.underline for s in added.crop(x, x + 7))
            await pilot.click(editor, offset=(editor.gutter.left + x, editor.gutter.top))
            assert editor.cursor_location == (0, start)
            editor.move_cursor((0, 0))
            await pilot.click(editor, offset=(editor.gutter.left + x, editor.gutter.top + 1))
            assert editor.cursor_location == (0, start)
            # Selection and active-line backgrounds must not erase a positionless
            # failure, or make it look like the database underlined an exact token.
            await pilot.press('ctrl+a')
            editor.mark_run_error(start, start + 7, exact=False)
            selected = editor.render_line(1)
            assert all(s.style.italic and not s.style.underline for s in selected.crop(x, x + 7))
            assert not any(s.style.italic for s in selected.crop(x - 1, x))
            assert editor.selected_text == draft
            await pilot.press('x', 'ctrl+z')
            assert editor.text == draft and not editor.has_run_highlight
            assert deleted not in editor.text and editor.virtual_size.height == 1
    asyncio.run(run())


@pytest.mark.parametrize('wrap', [False, True])
def test_inline_edit_selection_colors_wrap_folds_and_undo(wrap):
    async def run():
        app = EditorApp()
        async with app.run_test(size=(68, 20)) as pilot:
            editor = app.query_one(QueryTextArea)
            editor.soft_wrap = wrap
            long = 'many wide words ' * 8
            head = f'SELECT\n old {long};\nSELECT 2;\nremoved tail'
            draft = 'SELECT\n new value;\nSELECT 2;\n'
            editor.load_text(draft)
            editor.focus()
            await pilot.pause()
            diff = inline_changes(head, draft)
            editor.set_inline_diff(diff)
            wrapped = editor.wrapped_document

            def render():
                return [editor.render_line(i).text for i in range(wrapped.height)]

            lines = render()
            old_row, new_row = 1, wrapped.location_to_offset((1, 0)).y
            assert '− old' in lines[old_row] and '+ new value;' in lines[new_row]
            assert new_row > 2 if wrap else new_row == 2
            assert 'removed tail' in lines[-2]
            def background(y):
                return next(s.style.bgcolor for s in editor.render_line(y) if 'value' in s.text or 'old' in s.text)
            assert background(old_row) != background(new_row)
            assert wrapped.offset_to_location(Offset(3, old_row)) == (1, 0)
            await pilot.click(editor, offset=(editor.gutter.left + editor.gutter_width + 1, editor.gutter.top + old_row))
            assert editor.cursor_location == (0, 0)
            await pilot.press('down')
            assert editor.cursor_location == (1, 0)
            await pilot.press('ctrl+a', 'ctrl+c')
            assert editor.selected_text == app.clipboard == draft
            editor.move_cursor((0, 0))
            await pilot.press('shift+f7')
            assert 'old' not in '\n'.join(render()) and ' new value;' not in '\n'.join(render())
            assert editor.text == draft
            await pilot.press('shift+f7')
            assert 'old' in '\n'.join(render())
            editor.move_cursor((1, len(' new value;')))
            await pilot.press('x')
            assert editor.text == draft.replace('value;', 'value;x')
            assert 'old' not in '\n'.join(render())  # No stale projection even before the worker runs.
            await pilot.press('ctrl+z')
            assert editor.text == draft
            editor.set_inline_diff(diff)
            editor.set_inline_diff(None)
            assert editor.virtual_size.height == 4 and 'removed tail' not in '\n'.join(render())

            editor.load_text('')
            editor.set_inline_diff(inline_changes('everything removed\n', ''))
            assert 'everything removed' in editor.render_line(0).text
            assert wrapped is not editor.wrapped_document and editor.text == ''
            assert editor.wrapped_document.location_to_offset((0, 0)).y == 1
            editor.load_text('unrelated page')
            assert editor.virtual_size.height == 1 and 'unrelated page' in editor.render_line(0).text
    asyncio.run(run())


def test_background_results_follow_current_target_and_toggle(monkeypatch):
    async def run():
        app = EditorApp()
        async with app.run_test(size=(70, 20)) as pilot:
            editor = app.query_one(QueryTextArea)
            started, release = Event(), Event()
            calls, status = [], []
            target = ('source-a', 'page', '/home', 'model.sql')
            def baseline(_home, relative):
                calls.append(relative)
                if len(calls) == 1:
                    started.set()
                    assert release.wait(3)
                    return 'old source\n'
                return 'old second\n'
            monkeypatch.setattr(inline_git, 'inline_git_baseline', baseline)
            control = InlineGit(editor, target=lambda: target, draft=lambda: editor.text, status=status.append)
            editor.load_text('current draft\n')
            control.toggle()
            try:
                assert await asyncio.to_thread(started.wait, 3)
                target = ('source-b', 'page', '/other', 'second.sql')
                editor.load_text('second draft\n')
                control.sync()
            finally:
                release.set()
            await app.workers.wait_for_complete()
            assert calls == ['model.sql', 'second.sql'] and 'old second' in editor.render_line(0).text
            editor.load_text('old second\n')
            control.changed()
            await pilot.pause(0.4)
            await app.workers.wait_for_complete()
            assert len(calls) == 2 and editor.virtual_size.height == 2  # Reuse the baseline.
            editor.load_text('draft again')
            control.changed()
            control.toggle()
            await pilot.pause(0.4)
            assert not control.enabled and editor.virtual_size.height == 1 and len(calls) == 2
            target = None
            control.toggle()
            assert not control.enabled and 'linked editable' in status[-1]
    asyncio.run(run())


def test_scrolling_and_page_keys_cross_removed_block():
    async def run():
        app = EditorApp()
        async with app.run_test(size=(60, 12)) as pilot:
            editor = app.query_one(QueryTextArea)
            draft = 'one\ntwo\nend'
            editor.load_text(draft)
            editor.focus()
            await pilot.pause()
            head = 'one\n' + ''.join(f'old {n}\n' for n in range(40)) + 'two\nend'
            editor.set_inline_diff(inline_changes(head, draft))
            editor.scroll_to(y=20, immediate=True, animate=False)
            assert 'old 19' in editor.render_line(0).text
            assert editor.cursor_location == (0, 0)
            editor.move_cursor((0, 1))
            await pilot.press('pagedown')
            assert editor.cursor_location == (1, 1)
            await pilot.press('pageup')
            assert editor.cursor_location == (0, 1)
            editor.set_inline_diff(None)
            assert editor.selected_text == '' and editor.text == draft and editor.max_scroll_y == 0
    asyncio.run(run())


def test_in_flight_diff_cannot_replace_a_newer_draft(monkeypatch):
    async def run():
        app = EditorApp()
        async with app.run_test(size=(60, 12)) as pilot:
            editor = app.query_one(QueryTextArea)
            editor.load_text('first\n')
            entered, release = Event(), Event()
            monkeypatch.setattr(inline_git, 'inline_git_baseline', lambda *_: 'HEAD\n')

            def compare(before, draft):
                if draft == 'first\n':
                    entered.set()
                    assert release.wait(3)
                return inline_changes(before, draft)

            monkeypatch.setattr(inline_git, 'inline_changes', compare)
            notices = []
            control = InlineGit(editor, target=lambda: ('source', 'page', '/project', 'model.sql'),
                                draft=lambda: editor.text, status=notices.append)
            control.toggle()
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                editor.load_text('HEAD\n')
                control.changed()
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause(0.4)
            await app.workers.wait_for_complete()
            assert editor.virtual_size.height == 2 and '−' not in editor.render_line(0).text
            assert len(notices) == 1 and '(+0, -0)' in notices[0]
    asyncio.run(run())
