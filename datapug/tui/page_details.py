"""Collapsible metadata for the open query page; generation never executes it."""
from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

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

if TYPE_CHECKING:
    from .app import DataPugApp


def page_title(page: dict) -> str:
    if link := page.get("dbt_file"):
        return link["path"]
    return page["title"] or next((line.strip() for line in page["document"].splitlines() if line.strip()),
                                 "Untitled query")


class CurrentPageTab(Horizontal):
    def on_click(self, event: events.Click) -> None:
        if event.button == 1:
            self.app._focus_editor()


class PinnedPageTabs(HorizontalScroll):
    """Lay out pins and the current page in saved page order, independently of close history."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._entries: list[tuple[str, str, str]] | None = None
        self._pins: dict[tuple[str, str, str], Horizontal] = {}
        self._active = ""
        self._viewport_width = 0

    def sync(self, pages: list[dict], active: str) -> None:
        entries = []
        for page in pages:
            if page["id"] == active:
                entries.append((active, "", ""))
            elif page.get("pinned"):
                if link := page.get("dbt_file"):
                    title = link["path"]
                    label = Path(title).stem
                else:
                    label = title = " ".join(page_title(page).split())
                entries.append((page["id"], label, title))
        if active and (active, "", "") not in entries:
            entries.append((active, "", ""))  # A new scratch may not have been saved yet.
        if entries == self._entries:
            return
        self._entries = entries
        current = self.query_one(CurrentPageTab)
        current.display = bool(active)
        self.display = bool(entries)

        previous, self._pins = self._pins, {}
        positions = {}
        for index, entry in enumerate(entries):
            if entry[0] == active:
                tab = current
            else:
                tab = previous.pop(entry, None)
                if tab is None:
                    tab = self._compact_tab(*entry)
                    self.mount(tab)
                self._pins[entry] = tab
            positions[tab] = index
        for obsolete in previous.values():
            if obsolete.has_focus_within:
                # Don't animate toward a neighboring button as this one disappears.
                self.screen.set_focus(self, scroll_visible=False)
            obsolete.remove()
        self.sort_children(key=lambda tab: positions.get(tab, len(positions)))
        if active != self._active:
            self._active = active
            self.call_after_refresh(self._reveal_current)

    @staticmethod
    def _compact_tab(page_id: str, label: str, title: str) -> Horizontal:
        caption = Content(label)
        tab = Horizontal(
            Button(caption, name=page_id, classes="document-tab pinned-page", tooltip=Content(title)),
            Button("×", name=page_id, classes="document-tab pinned-page-close", tooltip=Content(f"Close tab and unpin: {title}")),
            name=page_id, classes="pinned-tab",
        )
        tab.styles.width = caption.cell_length + 5  # caption padding and the three-cell close button
        return tab

    def _reveal_current(self) -> None:
        current = self.query_one(CurrentPageTab)
        if current.display:
            self.scroll_to_widget(current, animate=False, immediate=True)

    def on_resize(self, event: events.Resize) -> None:
        if self._viewport_width != event.size.width:
            self._viewport_width = event.size.width
            self.call_after_refresh(self._reveal_current)


class DocumentView(Horizontal):
    """Request a representation; only the editor can confirm a conversion."""

    DEFAULT_CSS = """
    DocumentView { width: auto; height: 1; }
    DocumentView > Static { width: auto; height: 1; margin-right: 1; color: $text-muted; }
    DocumentView > Button { width: 5; min-width: 0; height: 1; padding: 0; }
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
                                                    ("raw", "Raw", "Edit raw YAML"), ("form", "Form", "Edit YAML as a form"))}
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

    def action_focus_segment(self, index: int) -> None:
        self._views[self._pair[index]].focus()

    @on(Button.Pressed)
    def _request_view(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.display and event.button.name is not None and event.button.name != self._active:
            self.post_message(self.Requested(event.button.name))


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
    def __init__(self, ide: DataPugApp, **kwargs) -> None:
        super().__init__(**kwargs)
        self.ide = ide
        self.page_id = ""
        self.worker: Worker | None = None
        self._saved: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        with Horizontal(id="page-details-heading"):
            yield Static("Page Details", classes="pane-title")
            yield Button("Generate with AI", id="page-details-generate", compact=True,
                         tooltip="Send this query to the configured AI provider to name and describe it; never runs it")
            yield Button("Cancel", id="page-details-cancel", compact=True)
        yield Input(placeholder="Page name", id="page-name")
        yield DraftTextArea("", id="page-description", soft_wrap=True)
        yield Static("Name and description autosave. AI receives only the query text.",
                     id="page-details-status", markup=False)

    def on_mount(self) -> None:
        self.query_one("#page-description", TextArea).border_title = "Description"
        self.query_one("#page-details-cancel", Button).display = False

    def sync(self) -> None:
        """Switch fields only with the open page, never a roster highlight."""
        page_id = self.ide._document_identity
        page = next((page for page in self.ide.session.workspace["pages"]
                     if page["id"] == page_id), {})
        saved = {"title": page.get("title", ""), "description": page.get("description", "")}
        switched = self.page_id != page_id
        if switched:
            self.cancel_generation()
            self.page_id = page_id
            self._status("Name and description autosave. AI receives only the query text.")
        if switched or saved != self._saved:
            if self.values() != saved:
                self._fill(saved["title"], saved["description"])
            self._saved = saved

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
        if self.worker is not None:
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
                self.ide.session.record_ai_accept(target[1], "utility", automatic=True)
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
                    self.query_one("#page-details-generate", Button).disabled = False
                    self.query_one("#page-details-cancel", Button).display = False

    @on(Button.Pressed, "#page-details-cancel")
    def cancel_generation(self) -> None:
        if self.worker is not None:
            self.worker.cancel()
            self.worker = None
        if self.is_mounted:
            self.query_one("#page-details-generate", Button).disabled = False
            self.query_one("#page-details-cancel", Button).display = False
            self._status("Generation cancelled; existing details kept.")
