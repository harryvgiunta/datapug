"""Proposed changes are controls and visual rows, never part of the SQL draft."""
import asyncio

import pytest
from textual import on
from textual.app import App, ComposeResult

from datapug.dbt_git import inline_changes
from datapug.line_patch import LinePatch
from datapug.tui.query_editor import QueryTextArea
from datapug.tui.review_controls import ApplyFileButton


class ReviewApp(App):
    def __init__(self, draft, *, wrap=True, numbers=True):
        super().__init__()
        self.draft = draft
        self.wrap = wrap
        self.numbers = numbers
        self.applies = []

    def compose(self) -> ComposeResult:
        self.editor = QueryTextArea(self.draft, soft_wrap=self.wrap, show_line_numbers=self.numbers,
                                    placeholder='Empty draft')
        yield self.editor

    @on(QueryTextArea.ApplyHunk)
    def record_apply(self, event):
        self.applies.append((event.editor, event.patch, event.hunk))


def frame(editor):
    return [editor.render_line(y).text for y in range(editor.scrollable_content_region.height)]


def cell(editor, y, x=2):
    return editor.gutter.left + editor.gutter_width + x, editor.gutter.top + y


@pytest.mark.parametrize('wrap,numbers', [(True, True), (False, False)])
def test_mouse_review_keeps_authored_selection_and_native_ink(wrap, numbers):
    async def run():
        # Exact raw source (mixed endings, no final newline) may differ from Textual's representation.
        before = 'SELECT 0;\r\nSELECT old;\nSELECT keep;\r\nSELECT gone;'
        after = before.replace('old', 'fresh').replace('SELECT gone;', '')
        patch = LinePatch.between(before, after)
        app = ReviewApp(before, wrap=wrap, numbers=numbers)
        async with app.run_test(size=(64, 16)) as pilot:
            editor = app.editor
            editor.focus()
            editor.set_pending_patch(patch)
            await pilot.press('ctrl+a', 'ctrl+c')
            draft = editor.text
            assert editor.selected_text == app.clipboard == draft
            lines = frame(editor)
            assert '−SELECT old;' in lines[1] and '+SELECT fresh;' in lines[2]
            assert 'Change 1/2' in lines[3] and 'SELECT keep;' in lines[4]
            assert '−SELECT gone;' in lines[5] and 'Change 2/2' in lines[6]
            removed, added = editor.render_line(1), editor.render_line(2)
            assert next(s.style.bgcolor for s in removed if 'old' in s.text) != next(
                s.style.bgcolor for s in added if 'fresh' in s.text)
            assert any(s.style.bold for s in removed if 'SELECT' in s.text)
            assert any(s.style.bgcolor == editor.get_component_styles('query--added').color.rich_color
                       for s in editor.render_line(3) if 'Apply' in s.text)

            await pilot.click(editor, offset=cell(editor, 2))       # projected SQL
            await pilot.click(editor, offset=cell(editor, 3, 12))   # caption outside the button
            assert not app.applies and editor.selected_text == draft
            await pilot.click(editor, offset=cell(editor, 6))
            assert app.applies == [(editor, patch, patch.hunks[1])]
            assert editor.selected_text == draft and editor.pending_patch is patch
            await pilot.click(editor, offset=cell(editor, 4, 3))
            assert editor.cursor_location == (2, 3)
            await pilot.press('x')
            assert editor.pending_patch is None and 'Apply' not in ''.join(frame(editor))
            assert editor.text == draft.replace('SELECT keep;', 'SELxECT keep;')
            await pilot.press('ctrl+z')
            assert editor.text == draft and editor.pending_patch is None
    asyncio.run(run())


def test_keyboard_reaches_changes_across_wrapping_folds_and_scrolling():
    async def run():
        draft = 'SELECT\n old;\n' + 'SELECT keep;\n' * 18 + 'SELECT tail;'
        proposed = draft.replace(' old;', '\t' + 'wide界 ' * 40 + 'end;').replace('tail', 'new_tail')
        patch = LinePatch.between(draft, proposed)
        app = ReviewApp(draft)
        async with app.run_test(size=(40, 10)) as pilot:
            editor = app.editor
            editor.focus()
            await pilot.press('shift+f7')
            assert ' old;' not in ''.join(frame(editor))
            editor.set_pending_patch(patch)
            assert '− old;' in frame(editor)[1]
            assert '+    wide界' in frame(editor)[2] and '+' in frame(editor)[3]
            await pilot.press('shift+f7', 'alt+j')
            assert any('>Apply edit<' in row and 'Change 1/2' in row for row in frame(editor))
            await pilot.press('alt+j', 'alt+a')
            assert any('>Apply edit<' in row and 'Change 2/2' in row for row in frame(editor))
            assert editor.scroll_offset.y > 0 and editor.cursor_location == (0, 0)
            assert app.applies == [(editor, patch, patch.hunks[1])]
            await pilot.press('alt+j', 'alt+a')
            assert app.applies[-1] == (editor, patch, patch.hunks[0])
            assert editor.text == draft
    asyncio.run(run())


def test_empty_editor_and_latest_git_overlay_never_share_controls():
    async def run():
        app = ReviewApp('')
        async with app.run_test(size=(48, 12)) as pilot:
            editor = app.editor
            editor.focus()
            editor.set_inline_diff(inline_changes('old HEAD\n', ''))
            patch = LinePatch.between('', 'SELECT 1;\r\n\r\n')
            editor.set_pending_patch(patch)
            editor.set_inline_diff(inline_changes('new HEAD\n', ''))
            lines = frame(editor)
            assert '+SELECT 1;' in lines[0] and lines[1].strip() == '+' and 'Apply' in lines[2]
            assert not any('HEAD' in row or 'Empty draft' in row for row in lines)
            await pilot.click(editor, offset=cell(editor, 2))
            assert app.applies == [(editor, patch, patch.hunks[0])] and editor.text == ''
            editor.set_pending_patch(None)
            assert '−new HEAD' in frame(editor)[0] and 'Apply' not in ''.join(frame(editor))
            editor.set_pending_patch(patch)
            editor.load_text('SELECT other;')
            assert editor.pending_patch is None and 'SELECT other;' in frame(editor)[0]
            assert all('Apply' not in row and 'HEAD' not in row for row in frame(editor))
    asyncio.run(run())


def test_horizontally_scrolled_button_uses_visible_hitbox_and_undo_clears_it():
    async def run():
        old = 'SELECT original;'
        app = ReviewApp(old, wrap=False)
        async with app.run_test(size=(42, 10)) as pilot:
            editor = app.editor
            editor.focus()
            await pilot.press('end', 'x')
            patch = LinePatch.between(editor.text, 'proposed ' * 12 + 'finish')
            editor.set_pending_patch(patch)
            editor.scroll_to(x=40, animate=False, immediate=True)
            assert editor.scroll_offset.x > 0 and 'Apply' in frame(editor)[2]
            await pilot.click(editor, offset=cell(editor, 2))
            assert app.applies == [(editor, patch, patch.hunks[0])]
            await pilot.press('ctrl+z')
            assert editor.text == old and editor.pending_patch is None and 'Apply' not in ''.join(frame(editor))
    asyncio.run(run())


def test_proposal_replaced_between_mouse_down_and_click_cannot_apply_either_version():
    from textual.events import MouseUp

    class SwitchOnRelease(ReviewApp):
        replacement = None

        @on(MouseUp, 'QueryTextArea')
        def switch_review(self):
            if self.replacement is not None:
                self.editor.set_pending_patch(self.replacement)
                self.replacement = None

    async def run():
        draft = 'SELECT 0;'
        app = SwitchOnRelease(draft)
        async with app.run_test(size=(48, 12)) as pilot:
            editor = app.editor
            editor.set_pending_patch(LinePatch.between(draft, 'SELECT 1;'))
            replacement = LinePatch.between(draft, 'SELECT 2;')
            app.replacement = replacement
            await pilot.click(editor, offset=cell(editor, 2))
            assert editor.pending_patch is replacement and 'SELECT 2;' in frame(editor)[1]
            assert not app.applies
            await pilot.click(editor, offset=cell(editor, 2))
            assert app.applies == [(editor, replacement, replacement.hunks[0])]
    asyncio.run(run())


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


def test_apply_file_button_does_not_accept_a_retargeted_patch():
    from textual.events import MouseUp

    class ButtonHost(App):
        first = LinePatch.between('first', 'FIRST')
        second = LinePatch.between('second', 'SECOND')

        def compose(self) -> ComposeResult:
            yield ApplyFileButton('Keep file', id='apply-file')

        def on_mount(self):
            self.approved = []
            self.query_one(ApplyFileButton).patch = self.first

        @on(MouseUp, '#apply-file')
        def switch_file(self):
            self.query_one(ApplyFileButton).patch = self.second

        @on(ApplyFileButton.Requested)
        def approve(self, event):
            self.approved.append(event.patch)

    async def run():
        app = ButtonHost()
        async with app.run_test() as pilot:
            assert await pilot.click('#apply-file')
            assert not app.approved
            assert await pilot.click('#apply-file')
            assert app.approved == [app.second]
    asyncio.run(run())
