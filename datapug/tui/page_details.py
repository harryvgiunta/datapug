"""Collapsible metadata for the open query page; generation never executes it."""
from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, cast

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical
from textual.content import Content
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option
from textual.worker import Worker, get_current_worker

from datapug.ai.client import AIError
from datapug.ai.page_details import generate_details
from .editing import DraftTextArea
from .query_activity import OrbitMark

if TYPE_CHECKING:
    from .app import DataPugApp


def page_title(page: dict) -> str:
    if link := page.get("dbt_file"):
        return link["path"]
    return page["title"] or next((line.strip() for line in page["document"].splitlines() if line.strip()),
                                 "Untitled query")


class FileTabPath(Static):
    """Show the basename before giving scarce tab space to a directory."""

    def render(self):
        path = str(self.content)
        if self.size.width and Content(path).cell_length > self.size.width:
            return Content.styled(path.rsplit("/", 1)[-1], "bold")
        return super().render()


class CurrentPageTab(Horizontal):
    def on_click(self, event: events.Click) -> None:
        if event.button == 1:
            cast("DataPugApp", self.app)._focus_editor(full=True)


class _CompactPageTab(Horizontal):
    DEFAULT_CSS = """
    _CompactPageTab > .tab-orbit {
        width: 2; height: 100%; color: $primary; background: $surface;
        content-align: right top; border-bottom: solid $foreground 20%;
    }
    """

    def __init__(self, page_id: str, label: str, title: str, pinned: bool) -> None:
        caption = Content(label)
        self._orbit = OrbitMark("", classes="tab-orbit")
        self._orbit.tooltip = Content(f"Running query: {title}")
        self._orbit.display = False
        self._open_button = Button(caption, name=page_id, classes="document-tab pinned-page", tooltip=Content(title))
        self._open_button.active_effect_duration = 0
        children = [self._orbit, self._open_button]
        if pinned:
            close_button = Button("×", name=page_id, classes="document-tab pinned-page-close",
                                  tooltip=Content(f"Close tab: {title}"))
            close_button.active_effect_duration = 0
            children.append(close_button)
        super().__init__(*children, name=page_id, classes="pinned-tab")

    def set_activity(self, started: float | None) -> None:
        busy = started is not None
        if self._orbit.display != busy:
            self._orbit.display = busy
        self._orbit.set_activity(started)

    @on(events.Click, ".tab-orbit")
    def _open_from_mark(self, event: events.Click) -> None:
        if event.button == 1:
            self._open_button.press()


class PinnedPageTabs(HorizontalScroll):
    """Lay out every open page as a horizontal tab in saved page order."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._entries: list[tuple[str, str, str, bool]] | None = None
        self._pins: dict[tuple[str, str, str, bool], _CompactPageTab] = {}
        self._query_run: tuple[str, float] | None = None
        self._active = ""
        self._viewport_width = 0

    def sync(self, pages: list[dict], active: str, *, open_pages: list[str] | set[str] | None = None,
             running: tuple[str, float] | None = None) -> None:
        owner, started = running if running is not None else (None, None)
        open_set = set(open_pages) if open_pages is not None else None
        active_entry = (active, "", "", False)
        entries = []
        for page in pages:
            page_id = page["id"]
            if page_id == active:
                entries.append(active_entry)
            else:
                is_open = (page_id in open_set) if open_set is not None else bool(page.get("pinned"))
                if is_open or page_id == owner:
                    if link := page.get("dbt_file"):
                        title = link["path"]
                        label = Path(title).stem
                    else:
                        label = title = " ".join(page_title(page).split())
                    entries.append((page_id, label, title, is_open))
        if active and active_entry not in entries:
            entries.append(active_entry)  # A new scratch may not have been saved yet.
        if entries == self._entries and running == self._query_run:
            return
        self._query_run = running
        current = self.query_one(CurrentPageTab)
        current.query_one(OrbitMark).set_activity(started if active == owner else None)
        if entries == self._entries:
            for (page_id, *_), tab in self._pins.items():
                tab.set_activity(started if page_id == owner else None)
            return
        self._entries = entries
        current.display = bool(active)
        self.display = bool(entries)

        previous, self._pins = self._pins, {}
        positions = {}
        mounted = False
        for index, entry in enumerate(entries):
            if entry[0] == active:
                tab = current
            else:
                tab = previous.pop(entry, None)
                if tab is None:
                    tab = _CompactPageTab(*entry)
                    self.mount(tab)
                    mounted = True
                self._pins[entry] = tab
                tab.set_activity(started if entry[0] == owner else None)
            positions[tab] = index
        for obsolete in previous.values():
            if obsolete.has_focus_within:
                # Don't animate toward a neighboring button as this one disappears.
                self.screen.set_focus(self, scroll_visible=False)
            obsolete.remove()
        self.sort_children(key=lambda tab: positions.get(tab, len(positions)))
        if active != self._active or mounted:
            self._active = active
            self.call_after_refresh(self._reveal_current)

    def _reveal_current(self) -> None:
        current = self.query_one(CurrentPageTab)
        if current.display and not self.content_region.contains_region(current.region):
            self.scroll_to_widget(current, animate=False, immediate=True)

    def watch_max_scroll_x(self) -> None:
        if self.is_mounted:
            self._reveal_current()

    def on_resize(self, event: events.Resize) -> None:
        if self._viewport_width != event.size.width:
            self._viewport_width = event.size.width
            self.call_after_refresh(self._reveal_current)


class DocumentView(Horizontal):
    """Request a representation; only the editor can confirm a conversion."""

    DEFAULT_CSS = """
    DocumentView { width: auto; height: 1; margin-right: 1; }
    DocumentView > Static { width: auto; height: 1; margin-right: 1; color: $text-muted; }
    DocumentView > Button { width: 5; min-width: 0; height: 1; padding: 0; line-pad: initial; }
    """
    BINDINGS = [
        Binding("left", "focus_segment(0)", "Focus first view", show=False),
        Binding("right", "focus_segment(1)", "Focus second view", show=False),
    ]

    class Requested(Message):
        def __init__(self, view: str) -> None:
            super().__init__()
            self.view = view

    def __init__(self) -> None:
        self._views = {name: Button(label, name=name, id=f"view-{name}", compact=True, tooltip=tooltip)
                       for name, label, tooltip in (("sql", "SQL", "Show native SQL"), ("dbt", "dbt", "Show dbt Jinja"),
                                                    ("raw", "Raw", "Edit raw YAML"), ("form", "Sheet", "Edit settings and tests in cells"))}
        super().__init__(Static("View"), *self._views.values(), id="dbt-view-controls")
        self._active = ""
        self.sync("sql")

    def sync(self, view: str) -> None:
        if view != self._active:
            self._active = view
            self._pair = ("raw", "form") if view in {"raw", "form"} else ("sql", "dbt")
            for name, button in self._views.items():
                button.display = name in self._pair
                button.set_class(name == view, "selected")
                if name in {"sql", "dbt"}:
                    label = "SQL" if name == "sql" else "dbt"
                    button.label = f"›{label}" if name == view else label

    def action_focus_segment(self, index: int) -> None:
        self._views[self._pair[index]].focus()

    @on(Button.Pressed)
    def _request_view(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.display and event.button.name is not None and event.button.name != self._active:
            self.post_message(self.Requested(event.button.name))


class GitDiffToggle(Horizontal):
    """Toggle inline Git diff on or off for the active project file."""

    DEFAULT_CSS = """
    GitDiffToggle { width: auto; height: 1; }
    GitDiffToggle > Static { width: auto; height: 1; margin-right: 1; color: $text-muted; }
    GitDiffToggle > Button { width: 4; min-width: 0; height: 1; padding: 0; }
    GitDiffToggle > #git-diff-off { width: 5; }
    """
    BINDINGS = [
        Binding("left", "focus_segment(0)", "Focus Git diff on", show=False),
        Binding("right", "focus_segment(1)", "Focus Git diff off", show=False),
    ]

    class Requested(Message):
        def __init__(self, enabled: bool) -> None:
            super().__init__()
            self.enabled = enabled

    def __init__(self, *, on_tooltip: str = "Show inline Git diff", off_tooltip: str = "Hide inline Git diff") -> None:
        self._buttons = (
            Button("On", name="on", id="git-diff-on", compact=True, tooltip=on_tooltip),
            Button("Off", name="off", id="git-diff-off", compact=True, tooltip=off_tooltip),
        )
        super().__init__(Static("Git diffs"), *self._buttons, id="git-diff-controls")
        self._enabled: bool | None = None
        self.sync(True)

    def sync(self, enabled: bool) -> None:
        if enabled != self._enabled:
            self._enabled = enabled
            self._buttons[0].set_class(enabled, "selected")
            self._buttons[1].set_class(not enabled, "selected")

    def action_focus_segment(self, index: int) -> None:
        self._buttons[index].focus()

    @on(Button.Pressed)
    def _request_diff(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.display and event.button.name in {"on", "off"}:
            want = event.button.name == "on"
            if want != self._enabled:
                self.post_message(self.Requested(want))


class CopyPageScreen(ModalScreen[str | None]):
    """Choose a destination without activating or reconnecting its workspace."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CopyPageScreen { align: center middle; }
    CopyPageScreen > Vertical {
        width: 64; max-width: 95%; height: auto; max-height: 95%;
        border: round $primary; padding: 0 1; background: $surface;
    }
    #copy-page-targets { height: auto; max-height: 12; }
    """

    def __init__(self, choices: list[tuple[str, str]]) -> None:
        super().__init__()
        self._choices = sorted(choices, key=lambda item: (item[0].casefold(), item[1]))

    def compose(self) -> ComposeResult:
        names = Counter(label.casefold() for label, _ in self._choices)
        with Vertical():
            yield Static("Copy page to workspace")
            yield Static("Choose a destination. Your current workspace stays open.")
            yield OptionList(*(Option(label if names[label.casefold()] == 1 else f"{label}\n  {key}", id=key)
                               for label, key in self._choices), id="copy-page-targets", markup=False)
            yield Button("Cancel", id="copy-page-cancel", compact=True)

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    @on(OptionList.OptionSelected, "#copy-page-targets")
    def _choose(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_id)

    @on(Button.Pressed, "#copy-page-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class PageDetails(Vertical):
    BINDINGS = [
        Binding("escape", "close", "Close page details", show=False, priority=True, id="page_details_close"),
    ]

    def __init__(self, ide: DataPugApp, **kwargs) -> None:
        super().__init__(**kwargs)
        self.ide = ide
        self.page_id = ""
        self.worker: Worker | None = None
        self._bg_workers: dict[str, tuple[Worker, bool]] = {}
        self._auto_attempted: set[tuple[str, str]] = set()
        self._saved: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        with Horizontal(id="page-details-heading"):
            yield Static("Page Details", classes="pane-title")
            yield Button("Document with AI", id="page-details-generate", compact=True,
                         tooltip="Send this query to the configured AI provider to name and describe it; never runs it")
            yield Button("Cancel", id="page-details-cancel", compact=True)
            yield Button(Content("[x]"), id="page-details-close", classes="pane-close", compact=True,
                         tooltip="Close Page Details (Esc)")
        yield Input(placeholder="Page name", id="page-name")
        yield DraftTextArea("", id="page-description", soft_wrap=True)
        yield Static("Name and description autosave. AI receives only the query text.",
                     id="page-details-status", markup=False)

    def on_mount(self) -> None:
        self.query_one("#page-description", TextArea).border_title = "Description"
        self.query_one("#page-details-cancel", Button).display = False

    @on(Button.Pressed, "#page-details-close")
    def action_close(self) -> None:
        self.display = False
        self.ide._focus_editor()

    def sync(self) -> None:
        """Switch fields only with the open page, never a roster highlight."""
        page_id = self.ide._document_identity
        page = next((page for page in self.ide.session.workspace["pages"]
                     if page["id"] == page_id), {})
        saved = {"title": page.get("title", ""), "description": page.get("description", "")}
        switched = self.page_id != page_id
        if switched:
            self._cancel_foreground()
            self.page_id = page_id
            if page_id in self._bg_workers:
                self._status("Documenting page with AI in background…")
            else:
                self._status("Name and description autosave. AI receives only the query text.")
        if switched or saved != self._saved:
            if self.values() != saved:
                self._fill(saved["title"], saved["description"])
            self._saved = saved
        self.sync_doc_button()

    def sync_doc_button(self) -> None:
        if not self.is_mounted:
            return
        active_id = self.ide._document_identity
        bg_busy = active_id in self._bg_workers
        fg_busy = self.worker is not None and active_id == self.page_id
        busy = bg_busy or fg_busy
        self.query_one("#page-details-generate", Button).disabled = busy
        self.query_one("#page-details-cancel", Button).display = busy

    def _fill(self, title: str, description: str) -> None:
        with self.prevent(Input.Changed, TextArea.Changed):
            self.query_one("#page-name", Input).value = title
            self.query_one("#page-description", TextArea).load_text(description)

    def values(self) -> dict[str, str]:
        return {"title": self.query_one("#page-name", Input).value,
                "description": self.query_one("#page-description", TextArea).text}

    @on(Input.Changed, "#page-name")
    @on(TextArea.Changed, "#page-description")
    def _changed(self) -> None:
        self.ide._queue_workspace_save()
        if self.ide._workspace_ready:
            self.ide.ai_panel.target_changed()

    def _status(self, message: str) -> None:
        self.query_one("#page-details-status", Static).update(message)

    def _target(self) -> tuple:
        return (self.ide._document_identity, self.ide.session.source_key(),
                self.ide.editor.text, self.values(), self.ide.session.ai_config, self.ide.session.ai_provider_revision)

    @on(Button.Pressed, "#page-details-generate")
    def generate(self) -> None:
        if self.worker is not None or self.ide._document_identity in self._bg_workers:
            return
        try:
            self.ide.session.ai_config.validate()
        except ValueError:
            self._status("Configure Settings → AI provider before generating details.")
            return
        self.ide._flush_workspace()
        target = self._target()
        self._status("Generating page details…")
        self.query_one("#page-details-generate", Button).disabled = True
        self.query_one("#page-details-cancel", Button).display = True
        self.worker = self.run_worker(self._generate(target), exit_on_error=False)
        self.sync_doc_button()

    async def _generate(self, target: tuple) -> None:
        try:
            title, description = await generate_details(
                target[4], target[2], on_usage=self.ide.session.ai_usage_recorder(target[1], "utility"))
            if self.ide._closing or not self.is_mounted:
                return
            if self.worker is not get_current_worker() or self.ide.function_mode or self._target() != target:
                self._status("Page, query, details or AI provider changed; generated details discarded. Generate again.")
                return
            self._fill(title, description)
            self.ide._flush_workspace()
            if target[3] != self.values():
                self.ide.session.record_ai_accept(target[1], "utility", automatic=False)
            self._status("Details generated and saved; query unchanged." if not self.ide._autosave_error
                         else "Details generated but not saved; resolve the workspace save error.")
        except asyncio.CancelledError:
            raise
        except AIError as exc:
            self._status(str(exc))
        except Exception:
            self._status("Unable to generate page details; existing details were kept.")
        finally:
            # A cancelled worker must not reset a newer request's controls.
            if self.worker is get_current_worker():
                self.worker = None
                if self.is_mounted:
                    self.query_one("#page-details-cancel", Button).display = False
                    self.sync_doc_button()

    def generate_background(self, page_id: str | None = None, *, submitted_document: str | None = None) -> bool:
        """Document a query page in the background without blocking editing or page switches."""
        automatic = submitted_document is not None
        if self.ide._closing or not self.is_mounted:
            return False
        target_id = page_id or self.ide._document_identity
        if not target_id or target_id in self._bg_workers:
            return False
        if target_id == self.page_id and self.worker is not None:
            return False
        if not automatic and self.ide.function_mode:
            return False
        try:
            self.ide.session.ai_config.validate()
        except ValueError:
            if not automatic:
                message = "Configure Settings → AI provider before generating details."
                self._status(message)
                self.ide._set_status(message)
            return False
        if self.ide.session.ai_credentials_missing:
            if not automatic:
                message = "Unlock or configure Settings → AI provider credentials before generating details."
                self._status(message)
                self.ide._set_status(message)
            return False
        if target_id == self.ide._document_identity and not self.ide.function_mode:
            self.ide._flush_workspace()
        source_key = self.ide.session.source_key()
        page = next((item for item in self.ide.session.workspace["pages"]
                     if item["id"] == target_id and item["source"] == source_key), None)
        if page is None or page.get("dbt_file"):
            return False
        document = (self.ide.editor.text if target_id == self.ide._document_identity and not self.ide.function_mode
                    else page.get("document", ""))
        if not document.strip() or len(document) > 65_536:
            if not automatic:
                message = "Write a SQL query before documenting page details."
                self._status(message)
                self.ide._set_status(message)
            return False
        details = (self.values() if target_id == self.page_id
                   else {"title": page.get("title", ""), "description": page.get("description", "")})
        if automatic:
            if document != submitted_document or details["title"].strip() or details["description"].strip():
                return False
            attempt_key = (target_id, document)
            if attempt_key in self._auto_attempted:
                return False
            self._auto_attempted.add(attempt_key)
        snapshot = (target_id, source_key, document, dict(details),
                    self.ide.session.ai_config, self.ide.session.ai_provider_revision)
        if not automatic:
            self._status("Documenting page with AI in background…")
            self.ide._set_status("Documenting page with AI in background…")
        worker = self.run_worker(self._generate_background(snapshot, automatic=automatic), exit_on_error=False)
        self._bg_workers[target_id] = (worker, automatic)
        self.sync_doc_button()
        return True

    async def _generate_background(self, snapshot: tuple, *, automatic: bool) -> None:
        target_id, source_key, document, initial_details, ai_config, provider_rev = snapshot
        current = get_current_worker()
        try:
            title, description = await generate_details(
                ai_config, document, on_usage=self.ide.session.ai_usage_recorder(source_key, "utility"))
            if self.ide._closing or not self.is_mounted:
                return
            if self._bg_workers.get(target_id, (None, False))[0] is not current:
                return
            if automatic and not self.ide.session.ai_auto_document_pages:
                return
            if self.ide.session.ai_config != ai_config or self.ide.session.ai_provider_revision != provider_rev:
                return
            pages = self.ide.session.workspace["pages"]
            page = next((item for item in pages if item["id"] == target_id and item["source"] == source_key), None)
            if page is None or page.get("dbt_file"):
                return
            is_active = (target_id == self.ide._document_identity
                         and source_key == self.ide._workspace_key
                         and not self.ide.function_mode)
            if is_active:
                if self.ide.editor.text != document or self.values() != initial_details:
                    return
                self._fill(title, description)
                self.ide._flush_workspace()
                if initial_details != self.values():
                    self.ide.session.record_ai_accept(source_key, "utility", automatic=automatic)
                message = ("Details generated and saved; query unchanged." if not self.ide._autosave_error
                           else "Details generated but not saved; resolve the workspace save error.")
                self._status(message)
                if not automatic:
                    self.ide._set_status(message)
            else:
                live_details = {"title": page.get("title", ""), "description": page.get("description", "")}
                if page.get("document", "") != document or live_details != initial_details:
                    return
                updated_pages = [
                    {**item, "title": title, "description": description} if item is page else item
                    for item in pages
                ]
                self.ide._capture_workspace()
                self.ide.save_workspace(pages=updated_pages, **self.ide._workspace_snapshot)
                if live_details != {"title": title, "description": description}:
                    self.ide.session.record_ai_accept(source_key, "utility", automatic=automatic)
                self.ide._refresh_pages()
                if not automatic:
                    self.ide._set_status(f"Documented page in background: {title}")
        except asyncio.CancelledError:
            raise
        except AIError as exc:
            if not automatic:
                self._status(str(exc))
                self.ide._set_status(str(exc))
        except Exception:
            if not automatic:
                message = "Unable to generate page details; existing details were kept."
                self._status(message)
                self.ide._set_status(message)
        finally:
            if self._bg_workers.get(target_id, (None, False))[0] is current:
                del self._bg_workers[target_id]
                if self.is_mounted:
                    self.sync_doc_button()

    def cancel_automatic_generations(self) -> None:
        for page_id, (worker, is_auto) in list(self._bg_workers.items()):
            if is_auto:
                worker.cancel()
                del self._bg_workers[page_id]
        self.sync_doc_button()

    def _cancel_foreground(self) -> None:
        if self.worker is not None:
            self.worker.cancel()
            self.worker = None

    @on(Button.Pressed, "#page-details-cancel")
    def cancel_generation(self) -> None:
        cancelled = False
        if self.worker is not None:
            self.worker.cancel()
            self.worker = None
            cancelled = True
        active_id = self.ide._document_identity or self.page_id
        if active_id and active_id in self._bg_workers:
            bg_worker, _ = self._bg_workers.pop(active_id)
            bg_worker.cancel()
            cancelled = True
        if self.is_mounted:
            self.sync_doc_button()
            if cancelled:
                self._status("Generation cancelled; existing details kept.")
