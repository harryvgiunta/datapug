"""Project-wide text/regex search and reviewed cross-file replacement."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static, Switch, TextArea
from textual.widgets.option_list import Option

from datapug.extensions import get_dbt_extension
from datapug.fs import ProjectError as DbtError
from datapug.tui.editing import DraftTextArea

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp


class ProjectSearchScreen(ModalScreen):
    """Project-wide text/regex search and reviewed cross-file replacement."""

    BINDINGS = [
        Binding("escape", "cancel", "Close"),
        Binding("space", "toggle_selected", "Toggle file", show=False),
    ]
    AUTO_FOCUS = "#psearch-query"
    DEFAULT_CSS = """
    ProjectSearchScreen {
        align: center middle;
        background: $background 65%;
    }
    ProjectSearchScreen .dbt-dialog {
        width: 104; max-width: 98%; height: 92%; max-height: 95%;
        border: thick $primary; background: $surface; padding: 1 2;
    }
    ProjectSearchScreen Static { height: auto; margin-bottom: 1; }
    ProjectSearchScreen .dbt-buttons { height: auto; }
    ProjectSearchScreen Button { margin-right: 1; }
    ProjectSearchScreen .psearch-row { height: auto; margin-bottom: 0; }
    ProjectSearchScreen .psearch-row Input { width: 1fr; margin-right: 1; }
    ProjectSearchScreen .psearch-opts { height: 1; margin-bottom: 1; }
    ProjectSearchScreen .psearch-opt-label { width: auto; padding: 0 1; color: $text-muted; }
    ProjectSearchScreen #psearch-body { height: 1fr; min-height: 8; }
    ProjectSearchScreen #psearch-files { width: 38; height: 1fr; margin-right: 1; }
    ProjectSearchScreen #psearch-preview { width: 1fr; height: 1fr; margin-top: 0; }
    ProjectSearchScreen #dbt-message { color: $text-warning; margin-bottom: 0; }
    """

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#dbt-close")
    def _close(self) -> None:
        self.dismiss(None)

    def _message(self, text: str) -> None:
        self.query_one("#dbt-message", Static).update(text)

    def __init__(
        self,
        ide: DataPugApp,
        home: str,
        *,
        initial_query: str = "",
        initial_replacement: str = "",
        regex: bool = False,
        case_sensitive: bool = True,
    ) -> None:
        super().__init__()
        self.ide = ide
        self.home = home
        self.workspace = ide._workspace_key
        self.source = ide.session.source
        self._initial_query = initial_query
        self._initial_replacement = initial_replacement
        self._initial_regex = regex
        self._initial_case = case_sensitive
        self.plan: Any = None
        self.selected_paths: set[str] = set()
        self.reviewed_paths: set[str] = set()
        self._replace_mode = False
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static(f"Project Search & Reviewed Replace · {Path(self.home).name}", markup=False)
            with Horizontal(classes="psearch-row"):
                yield Input(value=self._initial_query, placeholder="Search text or regex", id="psearch-query", compact=True)
                yield Input(value=self._initial_replacement, placeholder="Replace with (optional)", id="psearch-replace", compact=True)
                yield Input(placeholder="File glob (e.g. *.sql, *.yml)", id="psearch-glob", compact=True)
            with Horizontal(classes="psearch-opts"):
                yield Switch(value=self._initial_regex, id="psearch-regex")
                yield Static("Regex", classes="psearch-opt-label", markup=False)
                yield Switch(value=self._initial_case, id="psearch-case")
                yield Static("Case-sensitive", classes="psearch-opt-label", markup=False)
                yield Button("Search", id="psearch-run", variant="primary", compact=True)
                yield Button("Preview Replace", id="psearch-preview-replace", compact=True)
            with Horizontal(id="psearch-body"):
                listing = OptionList(id="psearch-files", markup=False)
                listing.border_title = "Matching files"
                yield listing
                yield DraftTextArea("", read_only=True, soft_wrap=False, id="psearch-preview")
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Open File", id="psearch-open", compact=True, disabled=True)
                yield Button("Toggle File", id="psearch-toggle", compact=True, disabled=True)
                yield Button("Apply Replace", id="psearch-apply", variant="primary", compact=True, disabled=True)
                yield Button("Close", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        if self._initial_query:
            self.call_after_refresh(self._start_search, False)

    def _same_site(self) -> bool:
        ide = self.ide
        return (
            self.is_mounted
            and ide.screen is self
            and not ide._closing
            and ide.session.dbt_enabled
            and ide.session.source is self.source
            and ide._workspace_key == self.workspace == ide.session.source_key()
            and self.home == ide.session.dbt_project_dir
        )

    def _workspace_guards(self) -> tuple[dict[str, str], frozenset[str], dict[str, str]]:
        drafts: dict[str, str] = {}
        dirty: set[str] = set()
        for _, link, state in self.ide._dbt_page_drafts(self.home, all_sources=True):
            path = link["path"]
            drafts[path] = state.authored
            if state.dirty:
                dirty.add(path)
        locked: dict[str, str] = {}
        mgr = self.ide.diff_controller.cached_manager(self.home)
        if mgr is not None:
            for path in mgr.locked_ai_paths():
                locked[path] = mgr.lock_reason(path) or "Locked in AI Review."
            if mgr.mode.value == "BRANCH_COMPARE":
                reason = mgr.lock_reason("") or "Read-only Branch Compare."
                for path in (*drafts.keys(), *(e.path for e in (self.plan.files if self.plan else ()))):
                    locked[path] = reason
        return drafts, frozenset(dirty), locked

    def _start_search(self, replace_preview: bool) -> None:
        if self._busy or not self._same_site():
            return
        query = self.query_one("#psearch-query", Input).value
        replacement = self.query_one("#psearch-replace", Input).value if replace_preview else None
        glob = self.query_one("#psearch-glob", Input).value
        regex = bool(self.query_one("#psearch-regex", Switch).value)
        case_sensitive = bool(self.query_one("#psearch-case", Switch).value)
        if not query:
            self._message("Enter text or a regular expression to search.")
            return
        self._busy = True
        self._replace_mode = replace_preview
        self._set_buttons_busy(True)
        self._message("Previewing cross-file replacements…" if replace_preview else "Searching project files…")
        drafts, dirty, locked = self._workspace_guards()
        mgr = self.ide.diff_controller.cached_manager(self.home)
        branch_locked_reason = (mgr.lock_reason("") if mgr is not None and mgr.mode.value == "BRANCH_COMPARE" else "")

        async def worker() -> None:
            try:
                dbt_ext = get_dbt_extension()
                if dbt_ext is None:
                    raise DbtError("Project-wide search requires the datapug-dbt extension.")
                psearch = dbt_ext.project_search_module()
                plan = await asyncio.to_thread(
                    psearch.search_project,
                    self.home,
                    query,
                    replacement=replacement,
                    regex=regex,
                    case_sensitive=case_sensitive,
                    include_glob=glob,
                    drafts=drafts,
                    dirty_paths=dirty,
                    locked_paths=locked,
                )
                if branch_locked_reason:
                    plan = psearch.ProjectSearchPlan(
                        root=plan.root,
                        query=plan.query,
                        replacement=plan.replacement,
                        regex=plan.regex,
                        case_sensitive=plan.case_sensitive,
                        include_glob=plan.include_glob,
                        files=tuple(
                            psearch.FileSearchResult(
                                path=f.path,
                                before=f.before,
                                matches=f.matches,
                                proposed_text=f.proposed_text,
                                dirty=f.dirty,
                                locked=True,
                                lock_reason=branch_locked_reason,
                            )
                            for f in plan.files
                        ),
                        total_matches=plan.total_matches,
                        truncated=plan.truncated,
                    )
                if not self._same_site():
                    return
                self.plan = plan
                self.selected_paths = {f.path for f in plan.replaceable_files}
                self.reviewed_paths.clear()
                self._populate_results()
            except (DbtError, OSError) as exc:
                if self._same_site():
                    self._message(str(exc) if isinstance(exc, DbtError) else "Could not search project files.")
            finally:
                self._busy = False
                if self.is_mounted:
                    self._set_buttons_busy(False)

        self.run_worker(worker(), group="project-search", exclusive=True)

    def _set_buttons_busy(self, busy: bool) -> None:
        self.query_one("#psearch-run", Button).disabled = busy
        self.query_one("#psearch-preview-replace", Button).disabled = busy
        if busy:
            self.query_one("#psearch-apply", Button).disabled = True
            self.query_one("#psearch-open", Button).disabled = True
            self.query_one("#psearch-toggle", Button).disabled = True
        else:
            self._sync_action_buttons()

    def _file_label(self, entry: Any) -> str:
        tags: list[str] = []
        if self._replace_mode and entry.proposed_text is not None:
            if entry.dirty:
                tags.append("dirty")
            elif entry.locked:
                tags.append("locked")
            else:
                tags.append("x" if entry.path in self.selected_paths else " ")
        prefix = f"[{tags[0]}] " if tags else ""
        return f"{prefix}{entry.path} ({len(entry.matches)})"

    def _populate_results(self) -> None:
        listing = self.query_one("#psearch-files", OptionList)
        listing.clear_options()
        plan = self.plan
        if plan is None or not plan.files:
            self.query_one("#psearch-preview", TextArea).load_text("")
            self._message("No matching files found.")
            self._sync_action_buttons()
            return
        for entry in plan.files:
            listing.add_option(Option(self._file_label(entry), id=entry.path))
        listing.highlighted = 0
        self._show_entry(plan.files[0])
        suffix = " (truncated)" if plan.truncated else ""
        if self._replace_mode:
            blocked = len(plan.blocked_files)
            msg = (f"{plan.total_matches} match(es) across {len(plan.files)} file(s){suffix} · "
                   f"{len(self.selected_paths)} ready to replace")
            if blocked:
                msg += f" · {blocked} blocked (dirty/locked)"
            self._message(msg)
        else:
            self._message(f"{plan.total_matches} match(es) across {len(plan.files)} file(s){suffix}.")
        self._sync_action_buttons()

    def _current_entry(self) -> Any | None:
        plan = self.plan
        listing = self.query_one("#psearch-files", OptionList)
        idx = listing.highlighted
        if plan is None or idx is None or not 0 <= idx < len(plan.files):
            return None
        return plan.files[idx]

    def _show_entry(self, entry: Any) -> None:
        preview = self.query_one("#psearch-preview", TextArea)
        if self._replace_mode and entry.proposed_text is not None:
            header = []
            if entry.dirty:
                header.append("BLOCKED: Open dirty draft — save or reload before cross-file replace.\n")
            elif entry.locked:
                header.append(f"BLOCKED: {entry.lock_reason or 'File is locked.'}\n")
            self.reviewed_paths.add(entry.path)
            preview.load_text("".join(header) + (entry.unified_diff() or "No text changes."))
        else:
            lines = [f"{m.line}:{m.column}  {m.line_text}" for m in entry.matches]
            preview.load_text("\n".join(lines))
        self._sync_action_buttons()

    def _sync_action_buttons(self) -> None:
        entry = self._current_entry()
        self.query_one("#psearch-open", Button).disabled = self._busy or entry is None
        can_toggle = bool(self._replace_mode and entry is not None and entry.can_replace)
        self.query_one("#psearch-toggle", Button).disabled = self._busy or not can_toggle
        can_apply = bool(self._replace_mode and self.plan is not None and self.selected_paths)
        self.query_one("#psearch-apply", Button).disabled = self._busy or not can_apply

    @on(OptionList.OptionHighlighted, "#psearch-files")
    def _highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        if self.plan and 0 <= event.option_index < len(self.plan.files):
            self._show_entry(self.plan.files[event.option_index])

    @on(OptionList.OptionSelected, "#psearch-files")
    def _open_highlighted(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._open_current()

    @on(Input.Submitted, "#psearch-query")
    @on(Input.Submitted, "#psearch-glob")
    @on(Button.Pressed, "#psearch-run")
    def _run_search(self) -> None:
        self._start_search(False)

    @on(Input.Submitted, "#psearch-replace")
    @on(Button.Pressed, "#psearch-preview-replace")
    def _run_replace_preview(self) -> None:
        self._start_search(True)

    @on(Button.Pressed, "#psearch-open")
    def _open_current(self) -> None:
        entry = self._current_entry()
        if entry is None or not self._same_site():
            return
        row = max(0, entry.matches[0].line - 1) if entry.matches else 0
        self.dismiss(("open", entry.path, row))

    @on(Button.Pressed, "#psearch-toggle")
    def action_toggle_selected(self) -> None:
        entry = self._current_entry()
        if not self._replace_mode or entry is None or not entry.can_replace:
            return
        if entry.path in self.selected_paths:
            self.selected_paths.discard(entry.path)
        else:
            self.selected_paths.add(entry.path)
        listing = self.query_one("#psearch-files", OptionList)
        listing.replace_option_prompt(entry.path, self._file_label(entry))
        self._sync_action_buttons()

    @on(Button.Pressed, "#psearch-apply")
    def _apply(self) -> None:
        plan = self.plan
        if self._busy or plan is None or not self.selected_paths or not self._same_site():
            return
        _, dirty, locked = self._workspace_guards()
        selected = tuple(sorted(self.selected_paths))
        self._busy = True
        self._set_buttons_busy(True)
        try:
            with self.ide.session.guard_dbt_files(self.home, *selected):
                dbt_ext = get_dbt_extension()
                if dbt_ext is None:
                    raise DbtError("Project-wide replace requires the datapug-dbt extension.")
                outputs = dbt_ext.project_search_module().apply_project_replace(plan, selected, dirty_paths=dirty, locked_paths=locked)
            self.ide._finish_dbt_paths(
                self.home,
                {Path(name): (name, file) for name, file in outputs.items()},
                f"Replaced across {len(outputs)} file(s).",
            )
            self.ide.reconcile_workspace(
                self.home,
                paths=tuple(outputs.keys()),
                refresh_explorer=False,
                invalidate_index=True,
                status_prefix=f"Replaced across {len(outputs)} file(s)",
            )
            self.dismiss(("replaced", tuple(outputs.keys()), 0))
        except (DbtError, OSError, ValueError) as exc:
            self._message(str(exc) if isinstance(exc, DbtError) else "Could not apply cross-file replacements safely.")
        finally:
            self._busy = False
            if self.is_mounted:
                self._set_buttons_busy(False)
