"""Present guarded chat edits on the authored file, never in its document text."""
from __future__ import annotations

from typing import TYPE_CHECKING, Self, cast

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import HorizontalScroll, Vertical
from textual.content import Content
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from datapug.diff_state import DiffMode
from datapug.line_patch import LineHunk, LinePatch
from .query_editor import QueryTextArea

if TYPE_CHECKING:
    from datapug.shadow_git import FileDiff
    from .ai import AIChat
    from .app import DataPugApp


class ReviewButton[T](Button):
    """A mouse press must end on the same review item it started on."""

    patch: T | None = None
    _mouse_patch: T | None = None

    def on_mouse_down(self, event: events.MouseDown) -> None:
        self._mouse_patch = self.patch if event.button == 1 else None

    async def _on_click(self, event: events.Click) -> None:
        event.prevent_default()
        event.stop()
        pressed, self._mouse_patch = self._mouse_patch, None
        if pressed is not None and pressed is self.patch:
            self.press()


class ApplyFileButton(ReviewButton["LinePatch | FileDiff"]):
    class Requested(Message):
        def __init__(self, patch: LinePatch | FileDiff) -> None:
            super().__init__()
            self.patch = patch

    def press(self) -> Self:
        if self.patch is not None and not self.disabled and self.is_on_screen:
            self.post_message(self.Requested(self.patch))
        return self


class _ApplyEditButton(ReviewButton[LineHunk]):
    viewer: QueryTextArea | None = None

    def on_focus(self) -> None:
        if self.viewer:
            self.viewer.call_after_refresh(self.viewer.reveal_selected_edit)

    def press(self) -> Self:
        viewer = self.viewer
        if viewer and viewer.pending_patch and self.patch and self.is_on_screen and not self.is_disabled:
            self.post_message(QueryTextArea.ApplyHunk(viewer, viewer.pending_patch, self.patch))
        return self


class FileReviewBar(Vertical):
    BINDINGS = [Binding("escape", "skip", "Skip for now", show=False),
                Binding("alt+j", "next_edit", "Next edit", show=False),
                Binding("tab,right", "step(1)", "Next action", show=False, priority=True),
                Binding("shift+tab,left", "step(-1)", "Previous action", show=False, priority=True)]
    warning = ""
    _bundle: tuple[tuple[str | None, LinePatch], ...] = ()
    _caption = ""

    DEFAULT_CSS = """
    FileReviewBar { display: none; height: auto; background: $panel; }
    FileReviewBar Static { padding: 0 1; }
    FileReviewBar #proposal-scope { color: $accent; text-style: bold; height: 1;
        text-wrap: nowrap; text-overflow: ellipsis; }
    FileReviewBar #proposal-warning { color: $warning; height: auto; }
    FileReviewBar HorizontalScroll { height: 1; padding: 0 1; scrollbar-size-horizontal: 0; }
    FileReviewBar #proposal-options { display: none; }
    FileReviewBar.narrow #proposal-actions {
        layout: grid; grid-size: 2 2; grid-rows: 1 1; height: 2;
    }
    FileReviewBar Button { width: auto; min-width: 0; padding: 0; margin-right: 1; }
    FileReviewBar Button:focus { text-style: bold underline; background: $accent; color: $text; }
    """

    def compose(self) -> ComposeResult:
        yield Static(id="proposal-scope", markup=False)
        yield Static(id="proposal-warning", markup=False)
        with HorizontalScroll(id="proposal-actions"):
            yield _ApplyEditButton("Apply edit", id="proposal-apply", variant="success", compact=True,
                                   tooltip="Apply only the selected edit (Alt+A in editor)")
            yield Button("Skip for now", id="proposal-skip", compact=True,
                         tooltip="Leave this proposal pending without writing it (Esc)")
            yield Button("Next edit", id="proposal-next", compact=True,
                         tooltip="Select the next edit (Alt+J), then Alt+A to apply it")
            yield Button("File / bundle ▾", id="proposal-group", compact=True)
        with HorizontalScroll(id="proposal-options"):
            yield ApplyFileButton("Apply this file", id="apply-file", compact=True)
            yield Button("Review bundle in chat", id="proposal-bundle", compact=True,
                         tooltip="Open the owning conversation to review and apply the remaining changes")
            yield Button("Back", id="proposal-back", compact=True)

    def on_mount(self) -> None:
        for button in self.query(Button):
            button.active_effect_duration = 0

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 54, "narrow")

    def show_patch(self, patch: LinePatch | None, label: str = "", *, position: int = 1,
                   total: int = 1, warning: str = "", page: bool = False,
                   viewer: QueryTextArea | None = None,
                   bundle: tuple[tuple[str | None, LinePatch], ...] = ()) -> None:
        self.display = patch is not None
        button = self.query_one(ApplyFileButton)
        edit = self.query_one(_ApplyEditButton)
        changed = button.patch is not patch
        if changed or self.warning != warning or len(bundle) != len(self._bundle):
            self._group(False)
        self.warning, self._bundle = warning, bundle
        button.patch = patch
        edit.viewer = viewer
        if patch is None:
            edit.patch = None
            return
        unit = "draft" if page else "file"
        button.label = f"Apply this {unit}"
        button.tooltip = f"Apply all remaining edits to this {unit} only"
        scope = f"{unit} {position} of {total}" if total > 1 else unit
        name = label if page else label.rsplit("/", 1)[-1]
        self._caption = f"{scope} · {name}"
        self.query_one("#proposal-scope").tooltip = Content(label)
        self.query_one("#proposal-group", Button).label = (f"{unit.title()} / bundle ▾" if len(bundle) > 1
                                                          else f"{unit.title()} ▾")
        chat = self.query_one("#proposal-bundle", Button)
        chat.display = len(bundle) > 1
        if chat.display:
            count = sum(path is not None for path, _ in bundle)
            extra = " + query" if count < len(bundle) else ""
            chat.label = f"Review {count} file{'s' if count != 1 else ''}{extra} in chat"
        note = self.query_one("#proposal-warning", Static)
        note.display = bool(warning)
        note.update(warning)
        if viewer:
            viewer.review_selection = self.select_edit
        self.select_edit(viewer.selected_edit_index if viewer else 0)
        if changed and viewer:
            viewer.call_after_refresh(viewer.reveal_selected_edit)

    def select_edit(self, index: int) -> None:
        patch = self.query_one(ApplyFileButton).patch
        if isinstance(patch, LinePatch):
            self.query_one(_ApplyEditButton).patch = patch.hunks[index]
            self.query_one("#proposal-scope", Static).update(
                f"PROPOSED · NOT WRITTEN · edit {index + 1}/{len(patch.hunks)} · {self._caption}")

    def action_step(self, direction: int) -> None:
        buttons = [button for button in self.query(Button) if button.is_on_screen and not button.disabled]
        focused = self.app.focused
        if isinstance(focused, Button) and focused in buttons:
            buttons[(buttons.index(focused) + direction) % len(buttons)].focus()

    def _group(self, show: bool) -> None:
        self.query_one("#proposal-actions").display = not show
        self.query_one("#proposal-options").display = show

    @on(Button.Pressed, "#proposal-group")
    def _open_group(self) -> None:
        self._group(True)
        self.query_one(ApplyFileButton).focus()

    @on(Button.Pressed, "#proposal-bundle")
    def _review_bundle(self) -> None:
        patch = self.query_one(ApplyFileButton).patch
        if isinstance(patch, LinePatch):
            self._group(False)
            cast("DataPugApp", self.app).pending_edits.open_bundle(patch, self._bundle)

    @on(Button.Pressed, "#proposal-back")
    @on(Button.Pressed, "#proposal-skip")
    def action_skip(self) -> None:
        if self.query_one("#proposal-options").display:
            self._group(False)
            self.query_one("#proposal-group").focus()
        elif isinstance(self.screen, NewFileReview):
            self.screen.action_back()
        else:
            cast("DataPugApp", self.app).pending_edits.skip()

    @on(Button.Pressed, "#proposal-next")
    def action_next_edit(self) -> None:
        viewer = self.query_one(_ApplyEditButton).viewer
        if viewer and viewer.pending_patch is self.query_one(ApplyFileButton).patch:
            self._group(False)
            viewer.focus()
            viewer.action_next_change()
            viewer.call_after_refresh(viewer.reveal_selected_edit)


class NewFileReview(ModalScreen[bool]):
    """Review a proposed file without opening a Page or changing the authored draft."""

    BINDINGS = [Binding("escape", "back", "Back")]
    DEFAULT_CSS = """
    NewFileReview { background: $surface; }
    NewFileReview QueryTextArea { height: 1fr; }
    NewFileReview Button { height: 1; width: auto; }
    """

    def __init__(self, review: PendingEdits, chat: AIChat, path: str) -> None:
        super().__init__()
        self.review, self.chat, self.path = review, chat, path
        self.proposal = chat.proposal

    def compose(self) -> ComposeResult:
        with Vertical():
            yield FileReviewBar()
            yield QueryTextArea(read_only=True, show_line_numbers=True, dialect=self.review.ide.session.dialect)
            yield Static("", id="review-status", markup=False)
            yield Button("Back", id="review-back", compact=True)

    def current_patch(self) -> LinePatch | None:
        if self.proposal is not self.chat.proposal or not self.review._available(self.chat):
            return None
        return self.chat.file_patches().get(self.path)

    def on_mount(self) -> None:
        self.call_after_refresh(self.review.sync)
        self.query_one(QueryTextArea).focus()

    @on(Button.Pressed, "#review-back")
    def action_back(self) -> None:
        self.dismiss(False)


class PendingEdits:
    def __init__(self, ide: DataPugApp) -> None:
        self.ide = ide
        self.current: tuple[AIChat, str | None, LinePatch] | None = None
        self._skipped: LinePatch | None = None

    def show_written(self, path: str) -> None:
        chat = self.ide.ai_panel.chat
        if chat and (patch := chat.file_patches().get(path)) is not None:
            self._skipped = patch
            self.sync()

    def skip(self) -> None:
        if self.current is None:
            return
        self._skipped = self.current[2]
        self.sync()
        self.ide.editor.focus()
        self.ide._set_status("Skipped for now. Reopen the proposal to review it. Nothing was written.")

    def _available(self, chat: AIChat) -> bool:
        ide, target = self.ide, chat.target
        manager = ide.diff_controller.cached_manager()
        if manager and manager.mode == DiffMode.BRANCH_COMPARE:
            return False
        # Selection is per scope (workspace, new-model folder, ...). Only the
        # panel's current chat owns the review, even with the sidebar hidden.
        return bool(chat is ide.ai_panel.chat and target and not target.unavailable
                    and chat.proposal and chat.context and not chat.worker
                    and not chat.closed and chat.selected and not chat.validation_error
                    and chat.source_key == ide._workspace_key == ide.session.source_key()
                    and ide.ai_chats._provider_current(chat) and not chat.context.replacement_guard(chat.proposal)
                    and (target == ide.ai_panel.snapshot() or ide._chat_page_current(target)
                         or ide.ai_chats._run_fix_current(chat, ide.ai_panel.snapshot())))

    def lineage_patches(self) -> dict[str, LinePatch]:
        """Include new dbt files which do not have graph nodes until publication."""
        ide = self.ide
        chat = ide.ai_panel.chat
        if (not ide.lineage.visible or not chat or not chat.target or not chat.proposal
                or chat.target.dbt_home != ide._dbt_home or not self._available(chat)):
            return {}
        return {path: patch for path, patch in chat.file_patches().items() if path and patch.hunks}

    def _open_file(self) -> tuple[AIChat, str | None, LinePatch] | None:
        ide = self.ide
        if ide.function_mode or not ide._document_identity or ide.editor.read_only or ide._yaml_form_page is not None:
            return None
        link = ide._dbt_file
        if link and ide._inline_git_target() is None:
            return None
        path = link['path'] if link else None
        chat = ide.ai_panel.chat
        if chat is None or (target := chat.target) is None or not self._available(chat):
            return None
        if path is None and (target.model_folder is not None or target.identity[1] != ide._document_identity):
            return None
        if link and target.dbt_home != link['project_dir']:
            return None
        patch = chat.file_patches().get(path)
        if patch and patch is not self._skipped and patch.hunks and patch.before == ide._page_document(ide.editor.text):
            return chat, path, patch
        return None

    def _warning(self, chat: AIChat, path: str | None) -> str:
        session = self.ide.session
        notes = []
        if chat.query_warning:
            notes.append("SQL check failed")
        if (chat.proposal and chat.proposal.kind == "dbt" and chat.target and chat.target.dbt_home
                and session.ai_dbt_hooks_authorized and session.ai_post_hooks):
            notes.append("Authorized dbt hooks after final Apply: " + " → ".join(session.ai_post_hooks))
        manager = self.ide.diff_controller.cached_manager()
        if path and manager and manager.is_locked(path):
            notes.append(manager.external_warnings.get(path) or "Earlier edits are on disk · review locked")
        return " · ".join(notes)

    def _show(self, bar: FileReviewBar, chat: AIChat, path: str | None, patch: LinePatch) -> None:
        bundle = tuple(chat.file_patches().items())
        paths: list[str | None] = [name for name, _ in bundle if name is not None] if path is not None else [None]
        viewer = bar.screen.query_one(QueryTextArea) if isinstance(bar.screen, NewFileReview) else self.ide.editor
        bar.show_patch(patch, path or chat.target_label, position=paths.index(path) + 1, total=len(paths),
                       warning=self._warning(chat, path), page=path is None, viewer=viewer, bundle=bundle)

    def sync(self, *, refresh_diff: bool = True) -> None:
        ide = self.ide
        if not ide._workspace_ready or ide._closing:
            return
        if ide.lineage.visible:
            ide.lineage.sync_pending_files()
        screen = ide.screen
        if isinstance(screen, NewFileReview) and screen.is_mounted:
            patch = screen.current_patch()
            viewer = screen.query_one(QueryTextArea)
            if patch is not None and viewer.pending_patch is not patch:
                viewer.file_format = "yaml" if screen.path.lower().endswith((".yml", ".yaml")) else "sql"
                viewer.load_text(patch.before)
            viewer.set_pending_patch(patch)
            modal_bar = screen.query_one(FileReviewBar)
            if patch is not None:
                self._show(modal_bar, screen.chat, screen.path, patch)
            else:
                modal_bar.show_patch(None)
        current = self._open_file()
        editor = ide.editor
        patch = current[2] if current else None
        if patch is None and self.current is None and editor.pending_patch is None:
            return
        bar = ide.screen_stack[0].query_one(FileReviewBar)
        changed = editor.pending_patch is not patch or (self.current is not None and current is None)
        self.current = current
        editor.leave_proposal = self.skip if current else None
        if not current:
            editor.review_selection = None
        editor.set_pending_patch(patch)
        if current:
            self._show(bar, *current)
        elif bar.display:
            bar.show_patch(None)
        if changed and refresh_diff:
            ide.diff_controller.sync_editor()

    def displayed(self, chat: AIChat, path: str | None, patch: LinePatch) -> bool:
        ide = self.ide
        if not self._available(chat):
            return False
        screen = ide.screen
        if isinstance(screen, NewFileReview):
            return (screen.chat is chat and screen.path == path and screen.current_patch() is patch
                    and screen.query_one(QueryTextArea).pending_patch is patch
                    and screen.query_one(FileReviewBar).is_on_screen)
        if ide.lineage.visible and (popup := ide.lineage.code_popup).display:
            return (path is not None and path == popup.path and self.lineage_patches().get(path) is patch
                    and popup.viewer.pending_patch is patch
                    and ide.lineage.can_apply_shown(patch))
        return (not ide._modal_open() and ide.editor.is_on_screen and ide.editor.pending_patch is patch
                and self.current == (chat, path, patch) and self._open_file() == self.current)

    def apply(self, patch: LinePatch, hunk: LineHunk | None = None) -> None:
        ide = self.ide
        screen = ide.screen
        popup = ide.lineage.code_popup if ide.lineage.visible and ide.lineage.code_popup.display else None
        if isinstance(screen, NewFileReview):
            chat, path = screen.chat, screen.path
        elif popup is not None:
            chat, path = ide.ai_panel.chat, popup.path
            if chat is None:
                return
        elif self.current is not None:
            chat, path, _ = self.current
        else:
            return
        if not self.displayed(chat, path, patch):
            return
        if popup is None or isinstance(screen, NewFileReview):
            bar = screen.query_one(FileReviewBar)
            if bar.warning != self._warning(chat, path):
                self.sync()
                ide._set_status("Review the updated Apply consequences before continuing.")
                return
        ok = ide.ai_chats.apply(chat, ide.ai_panel, path=path, patch=patch, hunk=hunk)
        self.sync()
        status = chat.status_text
        if not ok and chat.validation_error and path:
            status = f"{path} not written. {chat.validation_error} Request a fresh proposal."
            if chat.context and chat.proposal:
                applied = [draft.path for draft in chat.proposal.dbt_drafts
                           if draft.path != path and chat.context.publication_draft(draft).before != draft.before]
                if applied:
                    status = f"Already applied: {', '.join(applied)}. {status}"
        if isinstance(screen, NewFileReview):
            if ok and path not in chat.file_patches():
                screen.dismiss(True)
            else:
                screen.query_one('#review-status', Static).update(status)
        elif not ok:
            ide._set_status(status)
        elif popup is not None:
            remaining = chat.file_patches().get(path)
            if remaining is None:
                ide.lineage.close_show()
            else:
                popup.show_review(remaining)

    def open_bundle(self, patch: LinePatch, bundle: tuple[tuple[str | None, LinePatch], ...]) -> None:
        """Navigate only. The foreground chat owns approval and publication."""
        ide, screen = self.ide, self.ide.screen
        chat = ide.ai_panel.chat
        if not chat or len(bundle) < 2:
            return
        path = screen.path if isinstance(screen, NewFileReview) else self.current[1] if self.current else None
        if not self.displayed(chat, path, patch):
            return
        proposal = chat.proposal

        def reveal() -> None:
            if not self._available(chat) or chat.proposal is not proposal or ide._modal_open():
                return
            files = chat.file_patches()
            if len(files) != len(bundle) or any(files.get(key) is not shown for key, shown in bundle):
                return
            ide.open_ai_chat(chat.id)

            def focus_bundle() -> None:
                if chat.proposal is proposal and ide.ai_chats._foreground(chat, ide.ai_panel):
                    ide.ai_panel.query_one("#ai-review-files").focus()

            ide.call_after_refresh(focus_bundle)

        if isinstance(screen, NewFileReview):
            screen.dismiss(False)
            ide.call_after_refresh(reveal)
        else:
            reveal()

    def open(self, chat: AIChat, path: str | None) -> None:
        ide = self.ide
        target, proposal = chat.target, chat.proposal
        if not target or not proposal or not self._available(chat) or path not in chat.file_patches():
            return
        self._skipped = None
        if path is None:
            if target.identity[1] != ide._document_identity:
                ide.open_page(target.identity[1])
            ide._focus_editor()
        else:
            if ide.lineage.visible:
                if chat is ide.ai_panel.chat and path in self.lineage_patches():
                    ide.lineage.show_file(path)
                return
            draft = next(d for d in proposal.dbt_drafts if d.path == path)
            if not draft.before.revision and ide._dbt_page(target.dbt_home, path) is None:
                def opened(saved: bool | None) -> None:
                    if saved:
                        ide.open_dbt_file(target.dbt_home, path)

                ide.push_screen(NewFileReview(self, chat, path), opened)
                return
            ide.open_dbt_file(target.dbt_home, path)
        self.sync()
        if self.current and self.current[0] is chat and self.current[1] == path:
            ide.query_one(FileReviewBar).query_one(_ApplyEditButton).focus()
