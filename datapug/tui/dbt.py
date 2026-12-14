"""dbt project explorer and explicit workspace actions."""
from __future__ import annotations

import asyncio
import os
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from difflib import unified_diff
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.style import Style
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.suggester import SuggestFromList
from textual.widgets import (
    Button, Checkbox, Input, OptionList, Select, Static, Switch, TabbedContent, TabPane, TextArea, Tree,
)
from textual.widgets.option_list import Option
from textual.widgets.tree import TreeNode

from uuid import uuid4

from datapug.ai.client import AIError, credential_values, reject_credentials
from datapug.ai.dbt_validation import validate_dbt_sql
from datapug.ai.host_tools import HostToolBroker
from datapug.ai.overlay import WorkspaceOverlay
from datapug.ai.sandbox import SandboxRunner
from datapug.ai.tasks import TaskEnvelope
from datapug.dbt import DbtError, _yaml
from datapug.dbt_artifact_checks import artifact_attachment, check_artifact_references
from datapug.dbt_index import template_declarations
from datapug.dbt_column_rename import plan_column_rename
from datapug.dbt_create import (
    ARTIFACT_ROOTS, ArtifactFolder, ArtifactKind, project_file_destination, singular_test_destination,
)
from datapug.dbt_delete import (
    DbtFolderDelete, DbtFileDelete, apply_folder_delete, apply_file_delete, deletable_folders, deletable_files,
    DeleteFileKind, plan_folder_delete, plan_file_delete,
)
from datapug.dbt_docs import DbtDocs
from datapug.dbt_edits import DbtDraft, add_column_test, model_ref, save_dbt_drafts, singular_test
from datapug.dbt_files import DbtFile, DbtFiles, DbtModel, file_revision
from datapug.dbt_generic_tests import GenericTest, discover_generic_tests
from datapug.dbt_git import git_diff
from datapug.dbt_ignore import DbtIgnore
from datapug.dbt_index import DbtIndex, reserved_test_directory
from datapug.dbt_move import DbtFileMove, plan_file_move
from datapug.dbt_profiles import DbtTargetSettings, diagnose_postgres_route
from datapug.dbt_references import DbtReferences
from datapug.dbt_rename import DbtRenamePlan, apply_rename, plan_rename
from datapug.dbt_run import (
    INDIRECT_SELECTION_MODES, MODEL_RUN_SCOPES, UV_RUN_DBT_RUNTIME, DbtModelCommand, DbtNodeResult, DbtRun,
    DbtRunResult, DbtRuntime, IndirectSelection, dbt_named_selectors, find_dbt_runtime, prepare_dbt_run,
)
from datapug.dbt_source_edits import validate_source_path
from datapug.dbt_vars import VariableBaseline, read_project_vars, save_project_vars, validate_run_vars
from datapug.keybindings import key_label
from datapug.managed_profile import ManagedProfile, PostgresConnection
from datapug.yaml_form import YamlFormError
from datapug.yaml_test_cells import accepted_value_strings, edit_test, raw_test_name, test_choices
from .dbt_authoring import DbtProblems
from .lineage_inspector import DbtLineage
from .model_badges import WorkspaceModelBadges
from .dbt_completion import DbtTestCompletion, model_columns
from .editing import DraftTextArea
from .palette import CommandPalette, CompletionTextArea, FormEditorPane
from .query_editor import QueryTextArea
from .session import Session

if TYPE_CHECKING:
    from .app import DataPugApp


class DbtDialog(ModalScreen):
    BINDINGS = [Binding("escape", "cancel", "Close")]
    DEFAULT_CSS = """
    DbtDialog {
        align: center middle;
        background: $background 65%;
        .dbt-dialog {
            width: 88; max-width: 98%; height: auto; max-height: 95%;
            border: thick $primary; background: $surface; padding: 1 2;
        }
        Static { height: auto; margin-bottom: 1; }
        .dbt-buttons { height: auto; }
        Button { margin-right: 1; }
        TextArea { height: 8; margin-top: 1; }
        #dbt-diff-text { height: 1fr; min-height: 12; }
        .dbt-dialog.diff { height: 88%; }
        #dbt-message { color: $text-warning; }
    }
    """

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#dbt-close")
    def _close(self) -> None:
        self.dismiss(None)

    def _message(self, text: str) -> None:
        self.query_one("#dbt-message", Static).update(text)


class DbtRemoveProjectScreen(DbtDialog):
    AUTO_FOCUS = "#dbt-close"

    def __init__(self, home: str) -> None:
        super().__init__()
        self.home = home

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static("Remove project from the source list?")
            yield Static(self.home, markup=False)
            yield Static("Files, the database and saved drafts will be kept. Reopen with datapug <directory>. "
                         "To delete the example data later, remove its directory yourself.")
            with Horizontal(classes="dbt-buttons"):
                yield Button("Cancel", id="dbt-close")
                yield Button("Remove", id="dbt-remove-project", variant="warning")

    @on(Button.Pressed, "#dbt-remove-project")
    def _remove(self) -> None:
        self.dismiss(True)


@dataclass(frozen=True)
class DbtRunSelection:
    run: DbtRun | None
    result: DbtRunResult | None
    message: str
    jump: DbtNodeResult | None = None
    rerun: bool = False
    vars_override: str = field(default="", repr=False)
    fix_node: DbtNodeResult | None = None
    fix_all: bool = False


class _DbtRunNodeList(OptionList):
    """Modal node listing with distinct row navigation and inline [FIX] hit regions."""

    FIX_STYLE = Style(bold=True, underline=True, meta={"dbt_run_fix": True})
    BINDINGS = [Binding("shift+f", "request_fix", "AI fix")]
    publication = 0

    class FixRequested(OptionList.OptionSelected):
        """Ask AI to fix this exact failed node."""

    def render_line(self, y: int) -> Strip:
        return super().render_line(y).apply_meta({"dbt_run_publication": self.publication})

    def on_click(self, event: events.Click) -> None:
        event.prevent_default()
        event.stop()
        meta = event.style.meta
        index = meta.get("option")
        if event.button != 1 or meta.get("dbt_run_publication") != self.publication or index is None:
            return
        self.highlighted = index
        if meta.get("dbt_run_fix"):
            self.action_request_fix()
        else:
            self.action_select()

    def action_request_fix(self) -> None:
        if (index := self.highlighted) is not None:
            option = self.get_option_at_index(index)
            if option.id and option.id.isdecimal():
                self.post_message(self.FixRequested(self, option, index))


class DbtRunChoice(Vertical):
    """An explicit model choice in Runs; moving the highlight never runs dbt."""

    if TYPE_CHECKING:
        @property
        def app(self) -> DataPugApp: ...

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    DbtRunChoice { height: 1fr; padding: 0 1; }
    DbtRunChoice Static { height: auto; color: $text-muted; }
    DbtRunChoice OptionList { height: 1fr; }
    """

    def __init__(self, title: str, choices: tuple[str, ...], selected: Callable[[str], None]) -> None:
        super().__init__()
        self.title = title
        self.choices = choices
        self.selected = selected

    def compose(self) -> ComposeResult:
        yield Static(self.title, markup=False)
        yield OptionList(*(Option(Text(path), id=path) for path in self.choices), id="dbt-run-models", markup=False)
        yield Button("Cancel", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    @on(Button.Pressed, "#dbt-close")
    def action_cancel(self) -> None:
        self.app.runs_panel.close_config()

    @on(OptionList.OptionSelected, "#dbt-run-models")
    def _choose(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option_id is not None:
            self.app.runs_panel.close_config()
            self.selected(event.option_id)


class DbtRunScreen(DbtDialog):
    """Run dbt on saved files, or inspect results from a previous run."""

    if TYPE_CHECKING:
        @property
        def app(self) -> DataPugApp: ...

    BINDINGS = [
        Binding("f8", "cancel", "Cancel dbt", show=False),
        Binding("ctrl+enter", "query_shortcut", show=False, priority=True),
        Binding("ctrl+shift+enter", "submit_run", "Run dbt", show=False, priority=True),
        Binding("ctrl+r", "rerun", "Rerun selection", show=False),
        Binding("ctrl+g", "investigate", "Investigate test", show=False),
    ]
    DEFAULT_CSS = """
    DbtRunScreen #dbt-run-nodes { max-height: 14; }
    DbtRunScreen #dbt-run-actions { dock: bottom; height: 1; background: $surface; }
    DbtRunScreen #dbt-run-actions Button { width: 1fr; min-width: 0; }
    DbtRunScreen .dbt-run-vars { height: auto; }
    DbtRunScreen #dbt-run-vars { height: 6; margin: 0; }
    """
    _PAGE_SIZE = 60
    _FAILURES = {"error", "fail", "failed", "runtime error", "runtime_error"}
    _CHECKING = "Checking the project and workspace target…"
    _RUNNING = "Running dbt… (Esc or F8 cancels)"
    _FAILED = "dbt could not run"
    _CANCELLING = "Cancelling dbt…"
    _CANCELLED = "dbt cancelled · changes already committed may remain."

    def __init__(self, prepare: Callable[[str], DbtRun] | None, *, sql_source: str,
                 auto_close: bool = False, completed: tuple[DbtRun, DbtRunResult] | None = None,
                 can_rerun: bool = True, compile_reason: str = "", run_label: str = "",
                 vars_override: str = "", stale_reason: str = "", model_guard: Callable[[], bool] | None = None,
                 investigate: Callable[[DbtRun, DbtNodeResult], None] | None = None,
                 can_fix: bool = False, debug: bool = False) -> None:
        super().__init__()
        self._debug = debug
        self._offer_login = False
        if prepare is None and completed is None:
            raise ValueError("DbtRunScreen needs a command or a completed result.")
        self._prepare = prepare
        self._sql_source = sql_source
        self._auto_close = auto_close
        self._completed = completed
        self._can_rerun = can_rerun and not stale_reason
        self._can_fix = can_fix and not stale_reason
        self._stale_reason = stale_reason
        self._compile_reason = compile_reason
        self._run_label = run_label
        self._vars_override = vars_override
        self._model_guard = model_guard
        self._investigate = investigate
        self._reviewed: DbtRun | None = None
        self._approval = asyncio.Event() if compile_reason else None
        self._prepared: DbtRun | None = None
        self._execution: asyncio.Task[DbtRunSelection] | None = None
        self._selection: DbtRunSelection | None = None
        self._result_nodes: list[DbtNodeResult] = []
        self._first = 0

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dbt-dialog"):
            yield Static("Check dbt connection" if self._debug else "dbt command · saved project files")
            yield Static("", id="dbt-run-target", markup=False)
            yield Static(f"Native SQL connection (separate from dbt): {self._sql_source}", markup=False)
            if self._run_label and not self._debug:
                with Vertical(classes="dbt-run-vars", id="dbt-run-inputs"):
                    yield Static("Variable overrides (--vars) · YAML mapping, e.g. {lookback_days: 7}. "
                                 "Leave blank to use project defaults. Do not enter secrets.", markup=False)
                    yield DraftTextArea(self._vars_override, id="dbt-run-vars")
            yield Static("" if self._run_label else "Checking the project and workspace target…",
                         id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons", id="dbt-run-actions"):
                if self._run_label or self._debug:
                    yield Button(self._run_label or "Run dbt debug", id="dbt-run-start", variant="primary", compact=True,
                                 disabled=self._model_guard is not None, tooltip="Confirm dbt command · Ctrl+Shift+Enter")
                yield Button("Cancel", id="dbt-run-dismiss", variant="primary", compact=True)
                if self._approval is not None:
                    approve = Button("Compile", id="dbt-approve-compile", variant="primary", compact=True,
                                     tooltip="Confirm compilation · Ctrl+Shift+Enter")
                    approve.display = False
                    yield approve
                rerun = Button("Rerun (Ctrl+R)", id="dbt-run-rerun", compact=True,
                               tooltip="Rerun the same selection")
                rerun.display = False
                yield rerun
                inspect = Button("Investigate test", id="dbt-investigate", compact=True)
                inspect.display = False
                yield inspect
                fix_all = Button("FIX ALL FAILURES", id="dbt-run-fix-all", variant="error", compact=True,
                                 tooltip="Ask AI to fix all failures in this dbt run")
                fix_all.display = False
                yield fix_all
            help_text = Static("", id="dbt-run-help", markup=False)
            help_text.display = False
            yield help_text
            nodes = _DbtRunNodeList(id="dbt-run-nodes", markup=False)
            nodes.display = False
            yield nodes

    def on_mount(self) -> None:
        if self._completed is not None:
            run, result = self._completed
            self._show_command(run)
            self._show_result(self._outcome(run, result))
        elif self._model_guard is not None:
            self.run_worker(self._review_model, exit_on_error=False)
        elif not self._run_label:
            self._start()

    async def _review_model(self) -> None:
        """Resolve the saved file and profile locally. No subprocess before confirmation."""
        assert self._prepare is not None
        self._message("Checking the saved file and dbt profile…")
        try:
            self._reviewed = await asyncio.to_thread(self._prepare, self._vars_override)
        except (DbtError, OSError) as exc:
            self._message(str(exc) if isinstance(exc, DbtError) else "Cannot access the dbt project or profile.")
            if self._debug:
                self.query_one("#dbt-run-start").display = False
                self.query_one("#dbt-run-dismiss", Button).label = "Close"
            return
        self._show_command(self._reviewed)
        if self._reviewed.singular_test:
            effects = ("Writes upstream model materializations on the dbt target, then runs only this saved test."
                       if self._reviewed.verb == "build" else
                       "Runs only this saved test against existing models. No models are built.")
            self._message(f"{effects} Project hooks can write to the target; the test can store failures.")
        elif self._debug:
            run, session = self._reviewed, self.app.session
            text = "Checks your dbt profile, runtime, and target connection without building models."
            if run.target and (name := run.target.missing_password_env):
                if session.dbt_password_granted(run.root, run.project_revision, run.target, run.runtime):
                    text += "\nUsing the paired PostgreSQL password for this session."
                elif await asyncio.to_thread(session.can_share_dbt_password, run):
                    self._offer_login = True
                    start = self.query_one("#dbt-run-start", Button)
                    start.label = "Use connection password & run"
                    start.tooltip = "Allow this project and dbt runtime to use the paired login this session"
                    text += (f"\n{name} is not set. Use the paired PostgreSQL password for this target this session? "
                             "Only allow this if you trust this project and runtime. DataPug passes it to dbt commands "
                             "without writing it to profiles.yml or changing your shell.")
                else:
                    text += f"\nPassword variable {name} is not set. Set it before starting DataPug."
            self._message(text)
        else:
            self._message("This runs the model's tests on the dbt target; tests can store failures." if self._reviewed.verb == "test"
                          else "This writes model materializations and can execute project hooks on the dbt target.")
        self.query_one("#dbt-run-start", Button).disabled = False
        if self._debug and not self._run_label and not self._offer_login:
            self.action_submit_run()

    def _start(self) -> None:
        if self._prepare is not None:
            self._message(self._CHECKING)
            self._execution = asyncio.create_task(self._run(self._prepare, self._vars_override))
            self._execution.add_done_callback(self._finished)

    def action_query_shortcut(self) -> None:
        """Consume the editor query shortcut without activating a focused dbt button."""
        return

    @on(Button.Pressed, "#dbt-run-start")
    def action_submit_run(self, event: Button.Pressed | None = None) -> None:
        if self._approval is not None:
            if self._prepared is not None:
                self._approve_compile()
            return
        if not (self._run_label or self._debug) or self._execution is not None or self._selection is not None:
            return
        if self._debug and self.query_one("#dbt-run-start", Button).disabled:
            return
        if self._offer_login and event is None:
            # The generic Run shortcut is not consent to share a credential.
            self.query_one("#dbt-run-start", Button).focus()
            return
        if self._model_guard is not None and (self._reviewed is None or not self._model_guard()):
            self._message("The file or dbt workspace is not ready. Reopen dbt Run to review its target.")
            return
        if not self._debug:
            editor = self.query_one("#dbt-run-vars", DraftTextArea)
            try:
                self._vars_override = validate_run_vars(editor.text)
            except DbtError as exc:
                self._message(str(exc))
                editor.focus()
                return
            self.query_one("#dbt-run-inputs").display = False
        self.query_one("#dbt-run-start", Button).display = False
        self.query_one("#dbt-run-dismiss", Button).focus()
        self._start()

    def _show_command(self, run: DbtRun) -> None:
        target = run.target.destination if run.target else "Not resolved from project profiles"
        selection = f"\nSelection: {run.selector}" if run.selector else ""
        if run.singular_test:
            selection += f"\nSaved test: {run.model_path}"
        if run.verb == "run" and run.model_path:
            selection += f"\nScope: {MODEL_RUN_SCOPES[run.model_scope]}"
        if run.verb == "debug" and (directory := run.target.profiles_dir if run.target else run.profiles_dir):
            target += f"\nProfiles file: {directory / 'profiles.yml'}"
        variables = "\nPer-run variable overrides applied" if run.vars_override else ""
        artifacts = f"\nArtifacts: {run.artifact_dir}" if run.verb == "compile" else ""
        logs = "Temporary for this preview" if run.verb == "show" else str(run.log_dir / "dbt.log")
        self.query_one("#dbt-run-target", Static).update(
            f"Command: dbt {run.verb}{selection}\nRuntime: {run.runtime.label}\n"
            f"dbt profile / target: {target}{variables}\nProject: {run.root}{artifacts}\nLog: {logs}")

    def _progress(self, text: str) -> None:
        task = self._execution
        if text and task is not None and not task.cancelling() and self.is_mounted:
            # The runtime sends only classified progress, never subprocess output.
            self._message(text)

    async def _run(self, prepare: Callable[[str], DbtRun], vars_override: str) -> DbtRunSelection:
        try:
            run = await asyncio.to_thread(prepare, vars_override)
            if self._model_guard is not None:
                reviewed = self._reviewed
                if (not self._model_guard() or reviewed is None or run.target != reviewed.target
                        or run.selector != reviewed.selector or run.runtime != reviewed.runtime
                        or run.source_revision != reviewed.source_revision or run.verb != reviewed.verb
                        or run.model_path != reviewed.model_path or run.root != reviewed.root
                        or run.project_revision != reviewed.project_revision or run.model_scope != reviewed.model_scope):
                    raise DbtError("The dbt target or selection changed. Reopen dbt Run; nothing was executed.")
            self._prepared = run
            self._show_command(run)
            if self._approval is not None:
                self._message(f"{self._compile_reason}\n"
                              "Compile can connect to the dbt target and evaluate project macros. "
                              "It will not run or build models.")
                approve = self.query_one("#dbt-approve-compile", Button)
                approve.label = "Compile Project" if run.project_compile else "Compile & Switch"
                approve.display = True
                await self._approval.wait()
                approve.display = False
            if self._offer_login:
                await asyncio.to_thread(self.app.session.approve_dbt_password, run)
            self._message(self._RUNNING)
            return self._outcome(run, await self.app.session.with_dbt_password(run).execute(self._progress))
        except DbtError as exc:
            return DbtRunSelection(self._prepared, None, f"{self._FAILED} · {exc}")
        except OSError:
            return DbtRunSelection(self._prepared, None, "Could not access the dbt project files. Check permissions.")

    @staticmethod
    def _outcome(run: DbtRun, result: DbtRunResult) -> DbtRunSelection:
        return DbtRunSelection(run, result, result.message or f"dbt {run.verb} · exit {result.exit_code}")

    def _finished(self, task: asyncio.Task[DbtRunSelection]) -> None:
        if self._execution is not task or not self.app.is_running or not self.is_mounted:
            return
        self._execution = None
        selection = (DbtRunSelection(self._prepared, None, self._CANCELLED)
                     if task.cancelled() else task.result())
        run, result = selection.run, selection.result
        if (self._auto_close and self.app.screen is self and run and result and result.exit_code == 0
                and ((run.verb == "show" and result.preview_available)
                     or (run.verb == "compile" and result.compiled_sql))):
            self.dismiss(selection)
        else:
            self._show_result(selection)

    def _show_result(self, selection: DbtRunSelection) -> None:
        self._selection = selection
        result = selection.result
        summary = selection.message
        if result is not None:
            counts = Counter(node.status for node in result.nodes)
            suffix = "" if selection.run and selection.run.verb == "debug" else f" · {len(result.nodes)} node(s)"
            if counts:
                suffix += " (" + ", ".join(f"{status}: {count}" for status, count in sorted(counts.items())) + ")"
            exit_summary = f"Exit {result.exit_code}{suffix}"
            summary = f"{exit_summary}\n{result.message}" if result.message else exit_summary
            self._result_nodes = sorted(result.nodes, key=self._node_order)
        self._message(f"{summary}\n{self._stale_reason}" if self._stale_reason else summary)
        button = self.query_one("#dbt-run-dismiss", Button)
        button.label = "Close"
        button.disabled = False
        self.query_one("#dbt-run-rerun", Button).display = self._can_rerun
        self.query_one("#dbt-investigate", Button).display = bool(self._investigate and not self._stale_reason
                                                                 and any(n.evidence for n in self._result_nodes))
        has_failure = bool(
            (result is not None and (result.exit_code != 0 or any(n.status.casefold() in self._FAILURES for n in self._result_nodes)))
            or (result is None and selection.message and selection.message != self._CANCELLED)
        )
        self.query_one("#dbt-run-fix-all", Button).display = bool(self._can_fix and has_failure)
        if self._result_nodes:
            self._show_nodes(0)
            if self.app.screen is self:
                self.query_one("#dbt-run-nodes", _DbtRunNodeList).focus()
        elif self.app.screen is self:
            button.focus()

    @classmethod
    def _node_order(cls, node: DbtNodeResult) -> int:
        if node.status.casefold() in cls._FAILURES:
            return 0 if node.path else 1
        return 2 if node.path else 3

    def _show_nodes(self, first: int) -> None:
        self._first = first
        stop = min(first + self._PAGE_SIZE, len(self._result_nodes))
        options = [Option("‹ Previous page", id="previous")] if first else []
        for index in range(first, stop):
            node = self._result_nodes[index]
            failed = node.status.casefold() in self._FAILURES
            prefix = (("[FIX]", _DbtRunNodeList.FIX_STYLE), " ") if self._can_fix and failed else ()
            prompt = Text.assemble(*prefix, (node.status, "bold"), " · ", node.unique_id)
            if node.path:
                line = f":{node.row + 1}" if node.row is not None else ""
                prompt.append(f"\n  ↳ {node.path}{line}")
            if node.reason:
                prompt.append(f"\n  {node.reason}")
            options.append(Option(prompt, id=str(index)))
        if stop < len(self._result_nodes):
            options.append(Option("Next page ›", id="next"))
        listing = self.query_one("#dbt-run-nodes", _DbtRunNodeList)
        listing.publication += 1
        listing.display = True
        listing.set_options(options)
        listing.highlighted = int(bool(first))
        help_text = self.query_one("#dbt-run-help", Static)
        help_text.display = True
        instruction = "Enter changes pages." if self._stale_reason else "Enter opens nodes with a local file (↳) or changes pages."
        help_text.update(f"Nodes {first + 1}–{stop} of {len(self._result_nodes)} · {instruction}")

    @on(Button.Pressed, "#dbt-investigate")
    def action_investigate(self) -> None:
        listing = self.query_one("#dbt-run-nodes", _DbtRunNodeList)
        if self._stale_reason or not self._selection or not self._selection.run or not self._investigate:
            return
        option = listing.get_option_at_index(listing.highlighted).id if listing.highlighted is not None else None
        if option and option.isdecimal() and (node := self._result_nodes[int(option)]).evidence:
            self._investigate(self._selection.run, node)
        else:
            self._message("Select a local failed data test from this invocation to investigate.")

    @on(Button.Pressed, "#dbt-run-fix-all")
    def _fix_all(self) -> None:
        if self._can_fix and self._selection is not None:
            self.dismiss(replace(self._selection, fix_all=True))

    @on(OptionList.OptionSelected, "#dbt-run-nodes")
    def _open_node(self, event: OptionList.OptionSelected) -> None:
        if self._selection is None:
            return
        if isinstance(event, _DbtRunNodeList.FixRequested):
            if self._can_fix and event.option_id and event.option_id.isdecimal():
                node = self._result_nodes[int(event.option_id)]
                if node.status.casefold() in self._FAILURES:
                    self.dismiss(replace(self._selection, fix_node=node))
            return
        if event.option_id == "previous":
            self._show_nodes(self._first - self._PAGE_SIZE)
        elif event.option_id == "next":
            self._show_nodes(self._first + self._PAGE_SIZE)
        elif event.option_id is not None and not self._stale_reason:
            node = self._result_nodes[int(event.option_id)]
            if node.path:
                self.dismiss(replace(self._selection, jump=node))
            else:
                self.query_one("#dbt-run-help", Static).update(
                    "This node has no editable file in the current project. Select another node or page.")

    @on(Button.Pressed, "#dbt-run-rerun")
    def action_rerun(self) -> None:
        if self._can_rerun and self._selection is not None:
            run = self._selection.run
            self.dismiss(replace(self._selection, rerun=True,
                                 vars_override=run.vars_override if run else self._vars_override))

    @on(Button.Pressed, "#dbt-approve-compile")
    def _approve_compile(self) -> None:
        if self._approval is not None:
            self._approval.set()

    @on(Button.Pressed, "#dbt-run-dismiss")
    def action_cancel(self) -> None:
        task = self._execution
        if task is None:
            self.dismiss(self._selection)
        elif self._approval is not None and not self._approval.is_set():
            self.dismiss(None)
        elif not task.done() and not task.cancelling():
            self._message(self._CANCELLING)
            self.query_one("#dbt-run-dismiss", Button).disabled = True
            task.cancel()

    async def on_unmount(self) -> None:
        task, self._execution = self._execution, None
        if task is not None:
            if not task.done() and not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class _ManagedProfileScreen(DbtDialog):
    """A separate confirmation so Enter in Project Home never writes a profile."""

    AUTO_FOCUS = "#dbt-managed-target"
    DEFAULT_CSS = """
    _ManagedProfileScreen Static { margin-bottom: 0; }
    _ManagedProfileScreen Input { margin-bottom: 1; }
    """

    def __init__(self, owner: DBTScreen, profile: ManagedProfile, connection: PostgresConnection) -> None:
        super().__init__()
        self.owner = owner
        self.profile = profile
        self.connection = connection

    def compose(self) -> ComposeResult:
        profile, pg = self.profile, self.connection
        effect = (f"Add an output; keep default {profile.default} and all existing targets."
                  if profile.targets else "Create a private profiles.yml. The first output becomes its default.")
        with VerticalScroll(classes="dbt-dialog"):
            yield Static(f"{effect}\n{profile.path}\nProject: {profile.root} · profile: {profile.name}\n"
                         f"PostgreSQL: {pg.host}:{pg.port} · database {pg.database} · user {pg.user} · SSL {pg.sslmode}",
                         markup=False, id="dbt-managed-destination")
            yield Static("Save this profiles path, runtime and sources for ALL workspaces using this project. "
                         "Select the new target here and remember its pairing with this native SQL connection. "
                         "Native SQL stays unchanged.")
            yield Static("New dbt target")
            yield Input("" if profile.targets else "dev", compact=True, id="dbt-managed-target")
            yield Static("Build schema (where dbt writes models)")
            yield Input("dbt_dev", compact=True, id="dbt-managed-schema")
            yield Static("Threads (1–64)")
            yield Input("1", compact=True, id="dbt-managed-threads")
            yield Static("Password variable name (never enter the password here)")
            yield Input(compact=True, id="dbt-managed-env", placeholder="DBT_ENV_SECRET_…")
            yield Static("", id="dbt-managed-auth", markup=False)
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Save & debug…", id="dbt-managed-debug", compact=True, variant="primary")
                yield Button("Save only", id="dbt-managed-save", compact=True)
                yield Button("Cancel", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        self.watch(self.query_one("#dbt-managed-target", Input), "value", self._suggest_env)
        self.watch(self.query_one("#dbt-managed-env", Input), "value", self._auth_hint)
        for button in self.query(Button):
            button.active_effect_duration = 0

    def _auth_hint(self, name: str) -> None:
        self.query_one("#dbt-managed-auth", Static).update(
            "Set in this process. dbt will use the environment variable." if name and name in os.environ else
            "Not set. Choose Save & debug to review using this connection’s login for this session, "
            "or set the variable before starting DataPug. Standalone dbt needs the variable."
        )

    def _suggest_env(self, previous: str, target: str) -> None:
        def variable(name: str) -> str:
            suffix = "".join(c if c.isascii() and c.isalnum() else "_" for c in name[:101]).upper()
            return f"DBT_ENV_SECRET_PG_{suffix}_PASSWORD" if suffix else ""

        field = self.query_one("#dbt-managed-env", Input)
        if not field.value or field.value == variable(previous):
            field.value = variable(target)

    @on(Button.Pressed, "#dbt-managed-save, #dbt-managed-debug")
    def _confirm(self, event: Button.Pressed) -> None:
        try:
            if (self.owner._project().root != self.profile.root or self.owner._connection() != self.connection):
                raise DbtError("Project or native connection changed. Reopen the profile review.")
            settings = self.profile.create(
                self.owner.ide.session.storage_path, self.connection,
                target=self.query_one("#dbt-managed-target", Input).value,
                schema=self.query_one("#dbt-managed-schema", Input).value,
                threads=self.query_one("#dbt-managed-threads", Input).value,
                password_env=self.query_one("#dbt-managed-env", Input).value,
            )
        except DbtError as exc:
            self._message(str(exc))
        except OSError:
            self._message("Cannot publish the private profile. Check permissions and reopen the review.")
        else:
            self.dismiss((settings, event.button.id == "dbt-managed-debug"))


class DBTScreen(DbtDialog):
    """Share project paths by checkout; select a target only for this workspace."""

    DEFAULT_CSS = """
    DBTScreen .dbt-dialog { width: 92; max-width: 100%; }
    DBTScreen Static { margin-bottom: 0; }
    DBTScreen .dbt-buttons { layout: horizontal; }
    DBTScreen .dbt-buttons Button { width: auto; min-width: 0; margin-right: 1; }
    DBTScreen #dbt-mode-hint { color: $text-muted; margin-bottom: 0; }
    DBTScreen #dbt-route-status { color: $text-muted; margin-bottom: 0; display: none; }
    """

    def __init__(self, ide: DataPugApp, *, focus_field: str = "dbt-project-dir",
                 open_profile_maker: bool = False, **kwargs) -> None:
        super().__init__(**kwargs)
        self.ide = ide
        self.source = ide.session.source_key()
        self.focus_field = focus_field
        self.open_profile_maker = open_profile_maker
        self.homes = {os.path.normcase(home): home for home in ide.session.dbt_project_homes()} if ide.session.dbt_enabled else {}
        current_runtime = ide.session.dbt_runtime_path.strip()
        self._custom_runtime_path = "" if current_runtime == UV_RUN_DBT_RUNTIME else current_runtime

    def compose(self) -> ComposeResult:
        session = self.ide.session
        settings = session.dbt_target_settings(session.dbt_project_dir)
        with VerticalScroll(classes="dbt-dialog"):
            yield Static(
                "Run SQL (Ctrl+Enter) queries the native connection directly and never builds. "
                "dbt Run / Build / Test use profiles.yml below. Profiles path, runtime and sources are shared "
                "by project home. The target is saved separately for each workspace.",
                id="dbt-mode-hint",
                markup=False,
            )
            yield Static("Project home (directory containing dbt_project.yml)")
            if self.homes and not self.source.startswith("dbt:"):
                yield Select(((Text(home), home) for home in self.homes.values()), prompt="Reuse a saved project…",
                             id="dbt-saved-project", compact=True)
            yield Input(session.dbt_project_dir, placeholder="Local project directory", id="dbt-project-dir", compact=True)
            yield Static("Default sources YAML (project-relative)")
            yield Input(self.ide.session.dbt_sources_path, placeholder="Blank: sources.yml in the first model path",
                        id="dbt-sources-path", compact=True)
            yield Static("Path to dbt Profiles (directory or profiles.yml)")
            yield Input(settings.profiles_path, placeholder="Discover profiles.yml", id="dbt-profiles-path", compact=True)
            if session.dbt_enabled and session.connection_templates().get(self.source, {}).get("kind") == "postgres-live":
                yield Button("Create profile / add output from this PostgreSQL connection…",
                             id="dbt-manage-profile", compact=True)
            yield Static("Workspace dbt target")
            yield Input(settings.override, placeholder="Blank: use dbt environment or profile default",
                        id="dbt-target-override", compact=True)
            yield Static("Check Setup to see the resolved target, profiles path, and native match.", id="dbt-profile-targets",
                         markup=False)
            yield Static("", id="dbt-route-status", markup=False)
            yield Static("dbt runtime")
            yield Checkbox(
                "Use uv run dbt (run dbt through uv in this project)",
                value=self.ide.session.dbt_runtime_path.strip() == UV_RUN_DBT_RUNTIME,
                id="dbt-use-uv-run",
                compact=True,
            )
            yield Input(self.ide.session.dbt_runtime_path, placeholder="Blank: auto-detect dbt Core (or enter environment / executable / uv:dbt-sqlite)",
                        id="dbt-runtime-path", compact=True)
            yield Static("", id="dbt-runtime-status", markup=False)
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Open & Save Project Home", id="dbt-open", variant="primary", compact=True)
                yield Button("Check Setup", id="dbt-list-targets", compact=True)
                yield Button("Run dbt debug…", id="dbt-run-debug", compact=True)
                yield Button("Close", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        for button in self.query(Button):
            button.active_effect_duration = 0
        self.watch(self.query_one("#dbt-project-dir", Input), "value", self._home_changed, init=False)
        self.watch(self.query_one("#dbt-runtime-path", Input), "value", self._runtime_input_changed, init=False)
        if self.ide.session.dbt_enabled and self.ide.session.dbt_project_dir:
            self._check_setup()
        self.query_one(f"#{self.focus_field}", Input).focus()
        if self.open_profile_maker and self.ide.session.dbt_enabled:
            if self.ide.session.dbt_project_dir:
                self.call_after_refresh(self._review_profile)
            else:
                self._message("Choose a Project Home first, then click Create profile / add output…")

    @on(Select.Changed, "#dbt-saved-project")
    def _reuse_home(self, event: Select.Changed) -> None:
        if isinstance(event.value, str):
            project_dir = self.query_one("#dbt-project-dir", Input)
            unchanged = project_dir.value == event.value
            project_dir.value = event.value
            if unchanged:
                self._home_changed(event.value)
            event.select.clear()
            self._check_setup()

    def _home_changed(self, value: str) -> None:
        # Reset synchronously, even when the next action is Enter. Avoid resolving
        # arbitrary partial paths on every keystroke; consult only known homes.
        session = self.ide.session
        path = value.strip()
        try:
            home = self.homes.get(os.path.normcase(os.path.abspath(os.path.expanduser(path)))) if path else None
        except (OSError, RuntimeError, ValueError):
            home = None
        config = session.dbt_project_config(home) if home else None
        runtime_val = config.runtime_path if config else ""
        self._custom_runtime_path = "" if runtime_val.strip() == UV_RUN_DBT_RUNTIME else runtime_val.strip()
        self.query_one("#dbt-profiles-path", Input).value = config.profiles_path if config else ""
        runtime_input = self.query_one("#dbt-runtime-path", Input)
        with self.prevent(Input.Changed):
            runtime_input.value = runtime_val
        use_uv = self.query_one("#dbt-use-uv-run", Checkbox)
        with self.prevent(Checkbox.Changed):
            use_uv.value = runtime_val.strip() == UV_RUN_DBT_RUNTIME
        self.query_one("#dbt-sources-path", Input).value = config.sources_path if config else ""
        target = self.query_one("#dbt-target-override", Input)
        target.suggester = None
        target.value = session.dbt_target_settings(home).override if home else ""
        self.query_one("#dbt-profile-targets", Static).update("Check Setup to see the resolved target.")
        self.query_one("#dbt-route-status").display = False
        self.query_one("#dbt-runtime-status", Static).update("")
        self._message("")

    def _project(self) -> DbtFiles:
        if self.ide._closing or not self.ide.session.dbt_enabled or self.ide.session.source_key() != self.source:
            raise DbtError("The source changed. Reopen project setup.")
        return DbtFiles(self.query_one("#dbt-project-dir", Input).value.strip())

    def _connection(self) -> PostgresConnection:
        return PostgresConnection.from_template(self.ide.session.connection_templates().get(self.source, {}))

    @on(Button.Pressed, "#dbt-manage-profile")
    def _review_profile(self) -> None:
        if not self.is_mounted:
            return
        try:
            project = self._project()
            connection = self._connection()
            if runtime := self._runtime_path():
                find_dbt_runtime(project.root, runtime)
            if sources := self.query_one("#dbt-sources-path", Input).value.strip():
                validate_source_path(project, sources)
            profile = ManagedProfile.review(project, self.ide.session.storage_path)
        except DbtError as exc:
            self._message(str(exc))
            return
        except OSError:
            self._message("Cannot inspect the private profile. Check directory permissions.")
            return
        self.app.push_screen(_ManagedProfileScreen(self, profile, connection), self._profile_created)

    def _profile_created(self, choice: tuple[DbtTargetSettings, bool] | None) -> None:
        if choice is not None:
            settings, debug = choice
            self.query_one("#dbt-profiles-path", Input).value = settings.profiles_path
            self.query_one("#dbt-target-override", Input).value = settings.override
            self._save_project(managed=True, debug=debug)

    def _selection(self) -> DbtTargetSettings:
        return DbtTargetSettings(self.query_one("#dbt-profiles-path", Input).value.strip(),
                                 self.query_one("#dbt-target-override", Input).value.strip())

    def _runtime_path(self) -> str:
        return self.query_one("#dbt-runtime-path", Input).value.strip()

    @on(Checkbox.Changed, "#dbt-use-uv-run")
    def _toggle_uv_run(self, event: Checkbox.Changed) -> None:
        runtime_input = self.query_one("#dbt-runtime-path", Input)
        current = runtime_input.value.strip()
        if event.value:
            if current and current != UV_RUN_DBT_RUNTIME:
                self._custom_runtime_path = current
            runtime_input.value = UV_RUN_DBT_RUNTIME
        elif current == UV_RUN_DBT_RUNTIME:
            runtime_input.value = self._custom_runtime_path
        try:
            project = self._project()
        except (DbtError, OSError):
            return
        self._check_runtime(project)

    def _runtime_input_changed(self, value: str) -> None:
        stripped = value.strip()
        is_uv = stripped == UV_RUN_DBT_RUNTIME
        if not is_uv:
            self._custom_runtime_path = stripped
        use_uv = self.query_one("#dbt-use-uv-run", Checkbox)
        if use_uv.value != is_uv:
            with self.prevent(Checkbox.Changed):
                use_uv.value = is_uv

    def _check_runtime(self, project: DbtFiles, target=None) -> DbtRuntime | None:
        status = self.query_one("#dbt-runtime-status", Static)
        override = self._runtime_path()
        try:
            runtime = find_dbt_runtime(project.root, override, target=target)
        except DbtError as exc:
            status.update(str(exc))
        except OSError:
            status.update("Cannot inspect the dbt runtime. Check file permissions.")
        else:
            status.update(f"{'Selected' if override else 'Auto-discovered'} runtime: {runtime.label}")
            return runtime

    @on(Button.Pressed, "#dbt-list-targets")
    def _check_setup(self) -> None:
        target_input = self.query_one("#dbt-target-override", Input)
        target_input.suggester = None
        status = self.query_one("#dbt-profile-targets", Static)
        route_status = self.query_one("#dbt-route-status", Static)
        route_status.update("")
        route_status.display = False
        try:
            project = self._project()
        except (DbtError, OSError) as exc:
            status.update(str(exc))
            self.query_one("#dbt-runtime-status", Static).update("")
            return
        settings = self._selection()
        try:
            profile = settings.profile(project.root, project.config)
        except (DbtError, OSError) as exc:
            status.update(str(exc))
            self.query_one("#dbt-runtime-status", Static).update("")
            return
        if profile is None:
            self._check_runtime(project)
            try:
                searched = settings.profiles_directory(project.root) / "profiles.yml"
            except DbtError:
                searched = Path.home() / ".dbt" / "profiles.yml"
            status.update(
                f"No profiles.yml found (checked {searched}). "
                "Set Path to dbt Profiles to validate a target, or save for offline authoring."
            )
            return
        names = list(profile.outputs)
        session = self.ide.session
        matched = profile.suggest(session.connection_templates().get(self.source, {}))
        if matched:
            names.remove(matched)
            names.insert(0, matched)
        target_input.suggester = SuggestFromList(names)
        outputs = ", ".join(names[:8]) + (" … type to complete" if len(names) > 8 else "")
        origin = profile.target_origin(settings.override)
        try:
            target = profile.select(settings.override)
            resolved = f"dbt target: {target.destination}\nProfiles file: {target.profiles_dir / 'profiles.yml'}"
            runtime = self._check_runtime(project, target)
            if name := target.missing_password_env:
                if runtime and session.dbt_password_granted(project.root, project.config_revision, target, runtime):
                    resolved += "\nPassword: paired PostgreSQL login for this session."
                else:
                    resolved += f"\nPassword variable {name} is not set. "
                    if session.dbt_link(str(project.root), target.protection_key) == self.source:
                        resolved += "Run dbt debug to review the paired login."
                    else:
                        resolved += "Set it before starting DataPug."
            if target.adapter == "postgres":
                diag = diagnose_postgres_route(target, os.environ, source=session.source)
                if diag.route is not None and diag.matches_native is True:
                    route_status.update(
                        "Native match verified: PostgreSQL connection matches dbt target "
                        "(failure investigation & materialization diff ready)."
                    )
                    route_status.display = True
                elif diag.route is not None and diag.matches_native is False:
                    route_status.update(
                        f"dbt route verified ({diag.route.host}:{diag.route.port}/{diag.route.database}.{diag.route.schema}) · "
                        f"{diag.native_mismatch}"
                    )
                    route_status.display = True
                elif diag.reason:
                    route_status.update(f"Native verification note: {diag.reason} (dbt commands can still run.)")
                    route_status.display = True
        except DbtError as exc:
            resolved = str(exc)
            self.query_one("#dbt-runtime-status", Static).update("")
        status.update(f"{resolved}\nTarget from: {origin} · Outputs: {outputs}"
                      + (f" · Suggested: {matched}" if matched else ""))

    @on(Button.Pressed, "#dbt-run-debug")
    def _run_debug(self) -> None:
        try:
            project = self._project()
            settings = self._selection()
            runtime_path = self._runtime_path()
            # Validate inputs up front so obvious errors stay inline in Project Home.
            prepare_dbt_run(str(project.root), "", "", settings, "debug", runtime_path=runtime_path)
        except (DbtError, OSError) as exc:
            self._message(str(exc) if isinstance(exc, DbtError) else "Cannot prepare dbt debug for these settings.")
            return
        self._message("")
        root_str = str(project.root)
        source_key = self.source

        def guard() -> bool:
            return not self.ide._closing and self.ide.session.dbt_enabled and self.ide.session.source_key() == source_key

        def prepare(_: str) -> DbtRun:
            if not guard():
                raise DbtError("The workspace changed. Reopen dbt debug from Project Home.")
            run = prepare_dbt_run(root_str, "", "", settings, "debug", runtime_path=runtime_path)
            self.ide.session.check_dbt_dispatch(run.target)
            return run

        screen = DbtRunScreen(
            prepare,
            sql_source=self.ide.session.native_destination(),
            can_rerun=False,
            run_label="Run dbt debug",
            model_guard=guard,
            debug=True,
        )
        self.app.push_screen(screen, lambda _: self._check_setup())

    @on(Button.Pressed, "#dbt-open")
    @on(Input.Submitted, "#dbt-project-dir")
    @on(Input.Submitted, "#dbt-profiles-path")
    @on(Input.Submitted, "#dbt-target-override")
    @on(Input.Submitted, "#dbt-runtime-path")
    @on(Input.Submitted, "#dbt-sources-path")
    def _open_project(self) -> None:
        self._save_project(managed=False)

    def _save_project(self, *, managed: bool, debug: bool = False) -> None:
        try:
            project = self._project()
            settings = self._selection()
            target = settings.resolve(project.root, project.config)
            if settings.profiles_path and target:
                settings = DbtTargetSettings(str(target.profiles_dir), settings.override)
            runtime_path = self._runtime_path()
            if runtime_path:
                find_dbt_runtime(project.root, runtime_path)
            if not self.ide.set_dbt_project_dir(str(project.root), target_settings=settings, runtime_path=runtime_path,
                                                sources_path=self.query_one("#dbt-sources-path", Input).value.strip(),
                                                link_target=target if managed else None):
                raise DbtError("Project home could not be saved. Check workspace storage permissions.")
        except (DbtError, OSError) as exc:
            reason = str(exc) if isinstance(exc, DbtError) else "Cannot access the project or profile. Check permissions."
            self._message(("Profile output created, but settings not saved. " if managed else "") + reason)
        else:
            if debug:
                self._run_debug()
            else:
                self.dismiss(str(project.root))


class DbtNewModelScreen(DbtDialog):
    AUTO_FOCUS = "#dbt-model-manual"

    def __init__(self, home: str, folder: ArtifactFolder | None) -> None:
        super().__init__()
        self.home = home
        self.folder = folder

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            title = f"New Model in {self.folder.path.as_posix()}/" if self.folder else "New Model"
            yield Static(f"{title} · {self.home}", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Add Manually", id="dbt-model-manual", variant="primary", compact=True)
                yield Button("Add with AI", id="dbt-model-ai", compact=True)
                yield Button("Cancel", id="dbt-close", compact=True)

    @on(Button.Pressed, "#dbt-model-manual")
    def _manual(self) -> None:
        self.dismiss("manual")

    @on(Button.Pressed, "#dbt-model-ai")
    def _ai(self) -> None:
        self.dismiss("ai")


class DbtCreateScreen(DbtDialog):
    """Create one file in the project selected when the dialog opened."""

    BINDINGS = [Binding("ctrl+s", "create", "Create", show=False)]

    def __init__(self, ide: DataPugApp, home: str, *, model: bool, folder: ArtifactFolder | None,
                 initial_body: str = "") -> None:
        super().__init__()
        self.ide = ide
        self.home = home
        self.model = model
        self.folder = folder
        self.ai_kind: ArtifactKind | None = folder.ai_kind if folder is not None else None
        self.mode = "manual"
        self._manual_body = initial_body
        self._generation = 0
        self._worker = None
        self._review: tuple[tuple[Any, ...], str, str, Any, DbtIndex] | None = None
        self._choices: DbtIndex | None = None
        self._source = ide.session.source
        self._workspace = ide.session.source_key()

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dbt-dialog"):
            title = "New Model" if self.model else "New File"
            if self.folder is not None:
                title = f"New {self.folder.kind} in {self.folder.path.as_posix()}/"
            yield Static(f"{title} · {self.home}", markup=False)
            placeholder = "Model name or subfolder/name.sql" if self.model else "Project-relative file path"
            if self.folder is not None:
                placeholder = "Filename relative to this folder"
            yield Input(placeholder=placeholder, id="dbt-create-path")
            if self.model:
                yield Static("", id="dbt-create-model-dir", markup=False)
            yield Static("Contents (optional)", id="dbt-create-label")
            yield DraftTextArea(self._manual_body, show_line_numbers=True, id="dbt-create-body")
            if self.ai_kind is not None:
                yield Select([], prompt="Attach a model or source (optional)", id="dbt-create-resource")
                yield DraftTextArea(id="dbt-create-prompt")
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Create (Ctrl+S)", id="dbt-create-submit", variant="primary", compact=True)
                if self.ai_kind is not None:
                    yield Button("Add with AI", id="dbt-create-ai", compact=True)
                    yield Button("Generate", id="dbt-create-generate", variant="primary", compact=True)
                yield Button("Cancel", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        self.query_one("#dbt-create-path", Input).focus()
        self.query_one("#dbt-create-submit", Button).active_effect_duration = 0
        if self.ai_kind is not None:
            # A failed request or a mode switch can make the same button usable immediately.
            self.query_one("#dbt-create-ai", Button).active_effect_duration = 0
            self.query_one("#dbt-create-generate", Button).active_effect_duration = 0
            self._show_mode("manual")
        if self.model:
            try:
                project = DbtFiles(self.home)
                directory = project.directories("model-paths", "models")[0].relative_to(project.root)
            except (DbtError, OSError) as exc:
                self._message(str(exc))
            else:
                self.query_one("#dbt-create-model-dir", Static).update(f"Default model directory: {directory.as_posix()}/")

    def _workspace_current(self) -> bool:
        session = self.ide.session
        return (not self.ide._closing and session.dbt_enabled and session.source is self._source
                and self.ide._workspace_key == self._workspace == session.source_key()
                and session.dbt_project_dir == self.home)

    def _show_mode(self, mode: str) -> None:
        self.mode = mode
        prompt = mode == "prompt"
        self.query_one("#dbt-create-label", Static).update(
            {"manual": "Contents (optional)", "prompt": "Prompt", "review": "Review and edit generated SQL"}[mode])
        self.query_one("#dbt-create-body").display = not prompt
        self.query_one("#dbt-create-prompt").display = prompt
        self.query_one("#dbt-create-resource").display = prompt
        self.query_one("#dbt-create-submit", Button).disabled = False
        self.query_one("#dbt-create-submit").display = not prompt
        self.query_one("#dbt-create-generate").display = prompt
        button = self.query_one("#dbt-create-ai", Button)
        button.label = {"manual": "Add with AI", "prompt": "Back to manual", "review": "Edit prompt"}[mode]

    @on(Button.Pressed, "#dbt-create-ai")
    def _edit_prompt(self) -> None:
        editor = self.query_one("#dbt-create-body", TextArea)
        if self.mode == "prompt":
            self._cancel_request()
            self.query_one("#dbt-create-generate", Button).disabled = False
            self._show_mode("manual")
            if editor.text != self._manual_body:
                editor.load_text(self._manual_body)
            editor.focus()
            self._message("")
            return
        if self.mode == "manual":
            self._manual_body = editor.text
        self._review = None
        self._show_mode("prompt")
        self._message("")
        self.query_one("#dbt-create-prompt").focus()
        if self._choices is None:
            self.run_worker(self._load_choices, group="artifact-resources", exclusive=True, exit_on_error=False)

    def _index_reader(self):
        drafts = self.ide._dbt_project_drafts(self.home)
        target = self.ide.session.dbt_target_settings(self.home)
        return lambda: DbtIndex(DbtFiles(self.home), drafts, dialect=self._source.dialect, target_settings=target)

    async def _load_choices(self) -> None:
        try:
            index = await asyncio.to_thread(self._index_reader())
        except (DbtError, OSError):
            if self.is_mounted and self.mode == "prompt":
                self._message("Cannot read this project's model and source metadata.")
            return
        if self.is_mounted and self._workspace_current():
            self._choices = index
            options = sorted((item.label, item.key) for item in index.resources.values()
                             if item.kind in {"model", "source"} and item.path)
            self.query_one("#dbt-create-resource", Select).set_options((Text(label), key) for label, key in options)

    def _inputs(self) -> tuple:
        session = self.ide.session
        return (self.query_one("#dbt-create-path", Input).value, self.query_one("#dbt-create-prompt", TextArea).text,
                session.ai_config, session.ai_provider_revision,
                self.query_one("#dbt-create-resource", Select).value, session.ai_allow_schema_refreshes,
                session.dbt_target_settings(self.home), self.ide._dbt_project_drafts(self.home))

    def _cancel_request(self) -> None:
        self._generation += 1
        if self._worker is not None:
            self._worker.cancel()
            self._worker = None

    def on_unmount(self) -> None:
        self._cancel_request()

    @on(Input.Changed, "#dbt-create-path")
    @on(Select.Changed, "#dbt-create-resource")
    @on(TextArea.Changed, "#dbt-create-prompt")
    def _inputs_changed(self) -> None:
        if self._worker is not None or self._review is not None:
            self._cancel_request()
            self._review = None
            self._show_mode("prompt")
            self.query_one("#dbt-create-generate", Button).disabled = False
            self._message("Filename, resource or prompt changed. Generate a new draft.")

    @on(TextArea.Changed, "#dbt-create-body")
    def _review_references(self) -> None:
        if self.mode != "review" or self._review is None:
            return
        _, _, key, _, index = self._review
        submit = self.query_one("#dbt-create-submit", Button)
        try:
            check_artifact_references(index, self.query_one("#dbt-create-body", TextArea).text, key)
        except DbtError as exc:
            submit.disabled = True
            self._message(str(exc))
        else:
            submit.disabled = False
            self._message("")

    @on(Button.Pressed, "#dbt-create-generate")
    def _generate(self) -> None:
        folder = self.folder
        kind = self.ai_kind
        if kind is None or self.mode != "prompt" or self._worker is not None:
            return
        if not self._workspace_current():
            self._message("The dbt workspace changed. Reopen this dialog in the intended project.")
            return
        snapshot = self._inputs()
        filename, prompt, config, _, selection, share_columns, _, _ = snapshot
        key = selection if isinstance(selection, str) else ""
        if not prompt.strip():
            self._message("Enter a prompt before generating.")
            return
        try:
            config.validate()
        except ValueError:
            self._message("Configure an AI provider in Settings before generating.")
            return
        session = self.ide.session
        occupied = tuple(self.ide._dbt_open_paths(self.home))
        generation = self._generation
        button = self.query_one("#dbt-create-generate", Button)
        button.disabled = True
        self._message("Generating a draft…")

        def current() -> bool:
            return (self.is_mounted and self.app.screen is self and generation == self._generation
                    and self._workspace_current() and snapshot == self._inputs())

        async def request() -> None:
            try:
                try:
                    path = await asyncio.to_thread(lambda: project_file_destination(
                        DbtFiles(self.home), filename, model=False, occupied=occupied, folder=folder))
                except (DbtError, OSError) as exc:
                    if current():
                        self._message(str(exc))
                    return
                if not current():
                    return
                choices = self._choices
                if key and choices is None:
                    raise DbtError("The selected resource is not available. Reopen the dialog.")
                attachment = artifact_attachment(choices, key, share_columns=share_columns) if key and choices is not None else None

                async def current_index():
                    index = await asyncio.to_thread(self._index_reader())
                    if attachment != artifact_attachment(index, key, share_columns=share_columns):
                        raise DbtError("The selected resource changed. Reopen the dialog to refresh its metadata.")
                    return index

                if key:
                    await current_index()
                if not current():
                    return
                task_id = f"artifact-{uuid4().hex}"
                runtime = self.ide.ai_chats.runtime
                runtime.configured_omp_bin = session.omp_bin
                if getattr(session, "omp_transport_factory", None) is not None:
                    runtime._transport_factory = session.omp_transport_factory
                live_drafts = dict(self.ide._dbt_project_drafts(self.home))
                overlay = WorkspaceOverlay(
                    project_root=Path(self.home),
                    dbt_enabled=True,
                    live_drafts=live_drafts,
                )
                sandbox = SandboxRunner(mode="overlay", overlay=overlay)
                secrets = credential_values(config)
                broker = HostToolBroker(
                    session=session,
                    source=self._source,
                    source_key=self._workspace,
                    overlay=overlay,
                    sandbox=sandbox,
                    generation_check=current,
                    credentials=secrets,
                    allow_file_tools=True,
                    allow_db_tools=True,
                    allow_dbt_tools=False,
                    allow_shell_tool=False,
                )
                skill = "dbt-test-authoring" if kind == "test" else "dbt-macro-authoring"
                envelope = TaskEnvelope(
                    action_id=f"dbt-create-{kind}",
                    skill=skill,
                    request_class="agent",
                    source_key=self._workspace,
                    dialect=self._source.dialect,
                    server_version=self._source.server_version,
                    connected=session.source_connected(self._source.id),
                    dbt_enabled=True,
                    project_root=self.home,
                    file_path=path,
                    execution_mode="overlay",
                    dbt_preferences=session.dbt_preferences,
                    task_elapsed_seconds=session.ai_task_elapsed_seconds,
                )
                task_prompt = (
                    f"Create the dbt {kind} file at `{path}` using write_file.\n"
                    f"User request: {prompt}\n"
                )
                if attachment is not None:
                    task_prompt += (
                        f"Attached resource: {attachment.unique_id} via {attachment.call}\n"
                        + (
                            "Known columns: "
                            + ", ".join(f"{n} ({t})" if t else n for n, t in attachment.columns)
                            + "\n"
                            if attachment.columns
                            else ""
                        )
                    )
                try:
                    outcome = await runtime.run_turn(
                        chat_id=task_id,
                        envelope=envelope,
                        prompt=task_prompt,
                        config=config,
                        broker=broker,
                        on_event=lambda _ev: None,
                        on_ui_request=None,
                        on_usage=session.ai_usage_recorder(self._workspace, "utility"),
                        effort=config.effort,
                    )
                finally:
                    try:
                        await runtime.delete_chat(self._workspace, task_id)
                    except Exception:
                        pass
                if not current():
                    return
                if outcome.status != "completed":
                    raise AIError(outcome.error_message or "Draft generation did not complete.")
                staged = overlay.staged_files.get(path)
                if staged is None and len(overlay.staged_files) == 1:
                    staged = next(iter(overlay.staged_files.values()))
                if staged is None or staged.deleted or not staged.after_text.strip():
                    raise AIError(f"Expected the agent to stage `{path}` via write_file; no draft was produced.")
                sql = staged.after_text
                reject_credentials(sql, secrets)
                if any(ord(c) < 32 and c not in "\r\n\t" or c == "\x7f" for c in sql):
                    raise AIError("The generated file contains invalid control characters.")
                validate_dbt_sql(sql, self._source.dialect, dbt_file=True)
                declarations = template_declarations(sql)
                if kind == "macro" and not any(item.kind == "macro" for item in declarations):
                    raise AIError("The generated file does not define a dbt macro.")
                if kind != "macro" and declarations:
                    raise AIError(f"Expected a {kind} query, not a Jinja block declaration.")
                if current():
                    index = await current_index()
                    if current():
                        self._review = (snapshot, path, key, attachment, index)
                        self._show_mode("review")
                        editor = self.query_one("#dbt-create-body", TextArea)
                        editor.load_text(sql)
                        editor.focus()
                        self._review_references()
            except (AIError, DbtError) as exc:
                if current():
                    self._message(str(exc))
            except Exception:  # Do not display arbitrary provider exceptions or credentials.
                if current():
                    self._message("Could not generate a draft. Check AI settings or revise the prompt.")
            finally:
                if self.is_mounted and self.app.screen is self and generation == self._generation:
                    self._worker = None
                    button.disabled = False
                    if not current():
                        self._message("The project, source, provider or inputs changed. Draft discarded.")

        self._worker = self.run_worker(request, name="dbt artifact draft", exit_on_error=False)

    @on(Input.Submitted, "#dbt-create-path")
    async def _path_submitted(self) -> None:
        if self.mode == "manual":
            await self.action_create()
        else:
            self.query_one("#dbt-create-prompt" if self.mode == "prompt" else "#dbt-create-body").focus()

    @on(Button.Pressed, "#dbt-create-submit")
    async def action_create(self) -> None:
        if self.mode == "prompt":
            return
        if not self._workspace_current():
            self._message("The dbt workspace changed. Reopen this dialog in the intended project.")
            return
        if self.mode == "review" and (self._review is None or self._review[0] != self._inputs()):
            self._edit_prompt()
            self._message("The provider or inputs changed. Generate a new draft.")
            return
        destination = self.query_one("#dbt-create-path", Input).value
        body = self.query_one("#dbt-create-body", DraftTextArea).text
        try:
            if self.mode == "review":
                review = self._review
                assert review is not None
                _, _, key, attachment, _ = review
                index = await asyncio.to_thread(self._index_reader())
                if (not self.is_mounted or self.app.screen is not self or not self._workspace_current()
                        or self._review is not review or self._inputs() != review[0]
                        or body != self.query_one("#dbt-create-body", DraftTextArea).text):
                    raise DbtError("The workspace or review changed. Review the draft again.")
                if attachment != artifact_attachment(index, key, share_columns=self.ide.session.ai_allow_schema_refreshes):
                    raise DbtError("The selected resource changed. Reopen the dialog to refresh its metadata.")
                check_artifact_references(index, body, key)
            path = self.ide.create_dbt_file(self.home, destination, body, model=self.model, folder=self.folder,
                                            reviewed_path=self._review[1] if self._review is not None else None)
        except (DbtError, OSError) as exc:
            self._message(str(exc))
        else:
            if self.mode == "review":
                self.ide.session.record_ai_accept(self._workspace, "utility")
            self.dismiss(path)


class DbtMoveScreen(DbtDialog):
    """Preview one directory move without changing the model's name or text."""

    def __init__(self, ide: DataPugApp, home: str, path: str | None = None) -> None:
        super().__init__()
        self.ide, self.home = ide, home
        self._initial_path = path
        self.source = ide.session.source
        self.workspace = ide._workspace_key
        self.page = ide._document_identity
        self.plan: DbtFileMove | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dbt-dialog"):
            yield Static("Move Model")
            yield Select([], prompt="Select a model", id="dbt-move-model", disabled=True)
            yield Static("Destination folder (project-relative)")
            yield Input(placeholder="Folder under a configured model path", id="dbt-move-destination")
            yield Static("Loading models…", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Preview Move", id="dbt-move-submit", variant="primary", disabled=True)
                yield Button("Cancel", id="dbt-close")

    def _workspace_current(self) -> bool:
        ide = self.ide
        if (not ide._closing and ide.session.dbt_enabled and ide.session.source is self.source
                and ide.session.dbt_project_dir == self.home and ide._document_identity == self.page
                and ide._workspace_key == self.workspace == ide.session.source_key()):
            return True
        self._message("The workspace changed. Reopen Move Model in the intended project.")
        return False

    async def on_mount(self) -> None:
        def choices() -> tuple[str, ...]:
            project = DbtFiles(self.home)
            ignored = DbtIgnore(project)
            return tuple(path for path in project.models(ignore_directory=ignored.git_ignored) if not ignored.match_file(path))

        if not self._workspace_current():
            return
        try:
            paths = await asyncio.to_thread(choices)
        except (DbtError, OSError) as exc:
            self._message(str(exc))
            return
        if not self._workspace_current():
            return
        if not paths:
            self._message("No SQL or Python models found under the configured model paths.")
            return
        picker = self.query_one(Select)
        picker.set_options((Text(path), path) for path in paths)
        picker.disabled = False
        link = self.ide._dbt_file
        preferred = self._initial_path if self._initial_path in paths else (
            link["path"] if link and link["project_dir"] == self.home and link["path"] in paths else None
        )
        if preferred:
            picker.value = preferred
            self.query_one(Input).focus()
        else:
            picker.focus()
        self.query_one("#dbt-move-submit", Button).disabled = False
        self._message("")

    @on(Input.Submitted, "#dbt-move-destination")
    @on(Button.Pressed, "#dbt-move-submit")
    def _submit(self) -> None:
        ide = self.ide
        if not self._workspace_current():
            return
        picker, folder = self.query_one(Select), self.query_one(Input)
        button = self.query_one("#dbt-move-submit", Button)
        if not isinstance(source := picker.value, str):
            self._message("Select a model to move.")
            picker.focus()
            return
        try:
            if self.plan is None:
                self.plan = plan_file_move(DbtFiles(self.home), source, folder.value, model_only=True,
                                           dirty=ide._dbt_rename_dirty(self.home), occupied=ide._dbt_open_paths(self.home))
                self._message(f"{self.plan.source} → {self.plan.destination}\n"
                              "Folder-specific dbt settings and path selectors are not rewritten.")
                picker.disabled = folder.disabled = True
                button.label = "Apply Move"
                button.focus()
            else:
                ide.apply_dbt_file_move(self.home, self.plan)
                self.dismiss(None)
        except (DbtError, OSError) as exc:
            self.plan = None
            picker.disabled = folder.disabled = False
            button.label = "Preview Move"
            folder.focus()
            self._message(str(exc))


class DbtVarsScreen(DbtDialog):
    """Review and explicitly save the project vars mapping without running dbt."""

    BINDINGS = [Binding("ctrl+s", "save", "Save project variables", show=False)]
    DEFAULT_CSS = """
    DbtVarsScreen .dbt-dialog { height: 72%; }
    DbtVarsScreen #dbt-project-vars { height: 1fr; margin: 0 0 1 0; }
    """

    def __init__(self, home: str, guard: Callable[[], None]) -> None:
        super().__init__()
        self._home = home
        self._guard = guard
        self._before: VariableBaseline | None = None
        self._original = ""

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static("dbt Project Variables", id="dbt-vars-owner", markup=False)
            yield Static("Edit the YAML mapping under vars:. Package-specific variables are nested mappings. "
                         "Clear the editor to save an empty mapping.", markup=False)
            yield DraftTextArea(read_only=True, show_line_numbers=True, id="dbt-project-vars")
            yield Static("Loading project variables…", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Save (Ctrl+S)", id="dbt-vars-save", disabled=True, variant="primary", compact=True)
                yield Button("Cancel", id="dbt-close", compact=True)

    async def on_mount(self) -> None:
        try:
            self._before, self._original = await asyncio.to_thread(lambda: read_project_vars(DbtFiles(self._home)))
        except (DbtError, OSError) as exc:
            self._message(str(exc))
            return
        self.query_one("#dbt-vars-owner", Static).update(f"dbt Project Variables · {self._before.path}")
        editor = self.query_one("#dbt-project-vars", DraftTextArea)
        editor.load_text(self._original)
        editor.read_only = False
        editor.focus()
        self.query_one("#dbt-vars-save", Button).disabled = False
        self._message("")

    @on(Button.Pressed, "#dbt-vars-save")
    async def action_save(self) -> None:
        editor = self.query_one("#dbt-project-vars", DraftTextArea)
        if (before := self._before) is None or editor.read_only:
            return
        text = editor.text
        if text == self._original:
            self.dismiss(None)
            return
        button = self.query_one("#dbt-vars-save", Button)
        editor.read_only = button.disabled = True
        try:
            self._guard()
            saved = await asyncio.to_thread(lambda: save_project_vars(DbtFiles(self._home), before, text))
        except (DbtError, OSError) as exc:
            self._message(str(exc))
            editor.read_only = button.disabled = False
            editor.focus()
        else:
            self.dismiss((before.path, before.owner, saved) if saved != before.owner else None)


@dataclass(frozen=True)
class DbtRunOptions:
    command: DbtModelCommand
    selector: str
    state_path: str
    defer: bool
    vars_override: str = field(default="", repr=False)
    select: str = ""
    exclude: str = ""
    full_refresh: bool = False
    threads: int | None = None
    fail_fast: bool = False
    store_failures: bool = False
    indirect_selection: IndirectSelection | None = None


class DbtRunOptionsForm(Vertical):
    """Review a real dbt list result before running its selection."""

    if TYPE_CHECKING:
        @property
        def app(self) -> DataPugApp: ...

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    DbtRunOptionsForm { height: 1fr; padding: 0 1; }
    DbtRunOptionsForm VerticalScroll { height: 1fr; }
    DbtRunOptionsForm #dbt-run-options-fields, DbtRunOptionsForm Static { height: auto; }
    DbtRunOptionsForm Static { color: $text-muted; }
    DbtRunOptionsForm #dbt-run-options-vars { height: 3; }
    DbtRunOptionsForm #dbt-run-options-nodes { height: auto; max-height: 10; }
    DbtRunOptionsForm #dbt-message { color: $text-warning; }
    DbtRunOptionsForm .dbt-buttons { height: auto; }
    DbtRunOptionsForm .dbt-buttons Button { width: 1fr; min-width: 0; padding: 0; }
    DbtRunOptionsForm .dbt-flag-row { height: auto; }
    DbtRunOptionsForm .dbt-flag-row Static { width: auto; padding: 0 1; }
    """
    _COMMANDS: tuple[DbtModelCommand, ...] = ("run", "build", "test", "seed", "snapshot", "source-freshness")
    _COMMAND_LABELS: dict[DbtModelCommand, str] = {
        "run": "Run",
        "build": "Build",
        "test": "Test",
        "seed": "Seed",
        "snapshot": "Snapshot",
        "source-freshness": "Source freshness",
    }

    def __init__(self, home: str, prepare: Callable[[DbtRunOptions], DbtRun], guard: Callable[[DbtRun], None],
                 approved: Callable[[DbtRunOptions, DbtRun], None], *, project_build: bool = False,
                 initial_command: DbtModelCommand = "build", once: str = "") -> None:
        super().__init__(id="dbt-run-options")
        self._once = once
        self.home = home
        self.prepare = prepare
        self.guard = guard
        self.approved = approved
        self.options: DbtRunOptions | None = None
        self._project_build = project_build
        self._initial_command: DbtModelCommand = initial_command if initial_command in self._COMMANDS else "build"
        self.reviewed: DbtRun | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            with Vertical(id="dbt-run-options-fields"):
                yield Static("Custom selection")
                if self._once:
                    yield Static(f"This selection only · {self._once}", markup=False, id="dbt-run-once")
                yield Select(((self._COMMAND_LABELS[c], c) for c in self._COMMANDS), value=self._initial_command,
                             allow_blank=False, compact=True, id="dbt-run-options-command")
                yield Static("Named selector")
                yield Input(placeholder="Name from selectors.yml", max_length=256, compact=True, id="dbt-run-options-selector")
                yield Static("Select · space = union, comma = intersection")
                yield Input(placeholder="state:modified+ tag:daily", max_length=4096, compact=True, id="dbt-run-options-select")
                yield Static("Exclude")
                yield Input(placeholder="tag:slow", max_length=4096, compact=True, id="dbt-run-options-exclude")
                yield Static("State directory")
                yield Input(placeholder="Project-relative or absolute path", compact=True, id="dbt-run-options-state")
                yield Static("Defer to state manifest")
                yield Switch(animate=False, id="dbt-run-options-defer")
                yield Static("Execution controls")
                with Horizontal(classes="dbt-flag-row"):
                    yield Switch(animate=False, id="dbt-run-options-full-refresh")
                    yield Static("Full refresh (--full-refresh · rebuilds incremental models)", markup=False)
                with Horizontal(classes="dbt-flag-row"):
                    yield Switch(animate=False, id="dbt-run-options-fail-fast")
                    yield Static("Fail fast (--fail-fast)", markup=False)
                with Horizontal(classes="dbt-flag-row"):
                    yield Switch(animate=False, id="dbt-run-options-store-failures")
                    yield Static("Store failures (--store-failures)", markup=False)
                yield Static("Threads (--threads, optional 1–64)")
                yield Input(placeholder="Profile default", max_length=4, compact=True, id="dbt-run-options-threads")
                yield Static("Indirect selection (--indirect-selection)")
                yield Select(
                    [("Default", ""), *((mode, mode) for mode in INDIRECT_SELECTION_MODES)],
                    value="",
                    allow_blank=False,
                    compact=True,
                    id="dbt-run-options-indirect",
                )
                yield Static("Vars · YAML mapping (not copied)")
                yield DraftTextArea(id="dbt-run-options-vars")
                yield Static("", id="dbt-run-options-plan", markup=False)
            yield Static("", id="dbt-run-options-summary", markup=False)
            yield OptionList(id="dbt-run-options-nodes", markup=False)
            yield Static("", id="dbt-message", markup=False)
        with Horizontal(classes="dbt-buttons"):
            yield Button("Edit", id="dbt-run-options-edit", compact=True)
            yield Button("Copy CLI", id="dbt-run-options-copy", compact=True)
        with Horizontal(classes="dbt-buttons"):
            yield Button("Preview nodes", id="dbt-run-options-preview", variant="primary", compact=True)
            yield Button("Run selection", id="dbt-run-options-run", variant="primary", compact=True)
            yield Button("Cancel", id="dbt-close", compact=True)

    def _message(self, text: str) -> None:
        self.query_one("#dbt-message", Static).update(text)

    @on(Button.Pressed, "#dbt-close")
    def action_cancel(self) -> None:
        self.app.runs_panel.close_config()

    def on_mount(self) -> None:
        # The worker disables this button while busy; accept a retry as soon as validation returns.
        self.query_one("#dbt-run-options-preview", Button).active_effect_duration = 0
        self._set_review(False)
        self.query_one("#dbt-run-options-select", Input).focus()
        try:
            project = DbtFiles(self.home)
            names = dbt_named_selectors(project)
        except DbtError as exc:
            self._message(str(exc))
            return
        except OSError:
            self._message("Cannot read selectors.yml. Check the project and file permissions.")
            return
        if self._project_build and isinstance(project.name, str) and project.name.isascii() and project.name.isidentifier():
            self.query_one("#dbt-run-options-select", Input).value = f"package:{project.name}"
        if names:
            self.query_one("#dbt-run-options-selector", Input).suggester = SuggestFromList(names)

    @on(Input.Changed, "#dbt-run-options-selector, #dbt-run-options-select, #dbt-run-options-exclude, #dbt-run-options-threads")
    @on(Select.Changed, "#dbt-run-options-command, #dbt-run-options-indirect")
    @on(Switch.Changed, "#dbt-run-options-full-refresh, #dbt-run-options-fail-fast, #dbt-run-options-store-failures")
    def _update_plan(self) -> None:
        command = self.query_one("#dbt-run-options-command", Select).value
        named = self.query_one("#dbt-run-options-selector", Input).value.strip()
        select = self.query_one("#dbt-run-options-select", Input).value.strip()
        exclude = self.query_one("#dbt-run-options-exclude", Input).value.strip()
        threads = self.query_one("#dbt-run-options-threads", Input).value.strip()
        indirect = str(self.query_one("#dbt-run-options-indirect", Select).value or "")
        full_refresh = bool(self.query_one("#dbt-run-options-full-refresh", Switch).value)
        fail_fast = bool(self.query_one("#dbt-run-options-fail-fast", Switch).value)
        store_failures = bool(self.query_one("#dbt-run-options-store-failures", Switch).value)
        cmd_display = "source freshness" if command == "source-freshness" else str(command)
        flags = "".join(f" {flag} {value}" for flag, value in
                        (("--selector", named), ("--select", select), ("--exclude", exclude),
                         ("--threads", threads), ("--indirect-selection", indirect)) if value)
        if full_refresh:
            flags += " --full-refresh"
        if fail_fast:
            flags += " --fail-fast"
        if store_failures:
            flags += " --store-failures"
        if named and (select or exclude):
            plan = "Use either a named selector or select/exclude expressions, not both."
        elif flags or command in {"seed", "snapshot", "source-freshness"}:
            plan = f"Selection to preview: dbt {cmd_display}{flags}"
        else:
            plan = "No selection entered."
        self.query_one("#dbt-run-options-plan", Static).update(plan)

    def _set_review(self, review: bool) -> None:
        for name in ("summary", "nodes", "edit", "copy", "run"):
            self.query_one(f"#dbt-run-options-{name}").display = review
        for name in ("fields", "preview"):
            self.query_one(f"#dbt-run-options-{name}").display = not review

    @on(Input.Submitted)
    @on(Button.Pressed, "#dbt-run-options-preview")
    def _preview(self) -> None:
        if self.reviewed is not None or self.query_one("#dbt-run-options-preview", Button).disabled:
            return
        command = self.query_one("#dbt-run-options-command", Select).value
        named = self.query_one("#dbt-run-options-selector", Input).value.strip()
        select = self.query_one("#dbt-run-options-select", Input).value
        exclude = self.query_one("#dbt-run-options-exclude", Input).value
        if command not in {"seed", "snapshot", "source-freshness"} and not (named or select.strip() or exclude.strip()):
            self._message("Enter a named selector, selection expression or exclusion.")
            return
        selected_command: DbtModelCommand | None = next((c for c in self._COMMANDS if c == command), None)
        if selected_command is None:
            return
        raw_threads = self.query_one("#dbt-run-options-threads", Input).value.strip()
        threads: int | None = None
        if raw_threads:
            if not raw_threads.isdigit() or not 1 <= int(raw_threads) <= 64:
                self._message("Threads must be a whole number from 1 to 64.")
                return
            threads = int(raw_threads)
        raw_indirect = str(self.query_one("#dbt-run-options-indirect", Select).value or "")
        indirect: IndirectSelection | None = (
            raw_indirect if raw_indirect in INDIRECT_SELECTION_MODES else None  # type: ignore[assignment]
        )
        options = DbtRunOptions(
            selected_command,
            named,
            self.query_one("#dbt-run-options-state", Input).value.strip(),
            self.query_one("#dbt-run-options-defer", Switch).value,
            self.query_one("#dbt-run-options-vars", DraftTextArea).text,
            select,
            exclude,
            full_refresh=bool(self.query_one("#dbt-run-options-full-refresh", Switch).value),
            threads=threads,
            fail_fast=bool(self.query_one("#dbt-run-options-fail-fast", Switch).value),
            store_failures=bool(self.query_one("#dbt-run-options-store-failures", Switch).value),
            indirect_selection=indirect,
        )
        self.query_one("#dbt-run-options-preview", Button).disabled = True
        self.query_one("#dbt-run-options-fields").disabled = True
        self._message("Listing nodes with dbt. No models are being run.")
        self.run_worker(self._list(options), exclusive=True)

    async def _list(self, options: DbtRunOptions) -> None:
        try:
            run = await asyncio.to_thread(self.prepare, options)
            if not self.app.runs_panel.configuring(self):
                return
            self.guard(run)
            nodes, total = await self.app.session.with_dbt_password(run).list_nodes()
            if not self.app.runs_panel.configuring(self):
                return
            self.guard(run)
        except (DbtError, OSError) as exc:
            if self.app.runs_panel.configuring(self):
                self._message(str(exc) if isinstance(exc, DbtError) else "Cannot read the project or create temporary dbt output.")
        else:
            self.options = options
            self.reviewed = run
            self._set_review(True)
            selection = (f"--selector {run.named_selector}" if run.named_selector else
                         f"--select {run.selector}" if run.selector else "all nodes")
            if run.exclude:
                selection += " --exclude " + " ".join(run.exclude)
            controls: list[str] = []
            if run.full_refresh:
                controls.append("--full-refresh")
            if run.threads is not None:
                controls.append(f"--threads {run.threads}")
            if run.fail_fast:
                controls.append("--fail-fast")
            if run.store_failures:
                controls.append("--store-failures")
            if run.indirect_selection:
                controls.append(f"--indirect-selection {run.indirect_selection}")
            verb_display = "source freshness" if run.verb == "source-freshness" else run.verb
            flags_line = f"\nControls: {' '.join(controls)}" if controls else ""
            self.query_one("#dbt-run-options-summary", Static).update(
                f"dbt {verb_display} · {selection}{flags_line}\nTarget: {run.target.destination if run.target else 'unresolved'}\n"
                f"Project: {run.root}\nRuntime: {run.runtime.label}\nState: {run.state_path or 'none'} · "
                f"defer: {'on' if run.defer else 'off'}\n{total:,} selected node(s)" +
                (f" · showing first {len(nodes):,}" if len(nodes) < total else "") +
                "\ndbt evaluates the selection again at execution.")
            self.query_one("#dbt-run-options-nodes", OptionList).set_options(Option(Text(node)) for node in nodes)
            submit = self.query_one("#dbt-run-options-run", Button)
            submit.disabled = not total
            if total and self.has_focus_within:
                submit.focus()
            warn_fr = "REVIEW: --full-refresh will rebuild incremental models from scratch. " if run.full_refresh else ""
            self._message(warn_fr + ("Variable overrides applied. Copy CLI omits --vars; supply it privately. " if run.vars_override else "")
                          + "Run selection executes the command and its project hooks on this dbt target.")
        finally:
            if self.app.runs_panel.configuring(self):
                self.query_one("#dbt-run-options-preview", Button).disabled = False
                self.query_one("#dbt-run-options-fields").disabled = False

    @on(Button.Pressed, "#dbt-run-options-edit")
    def _edit(self) -> None:
        self.reviewed = None
        self.options = None
        self._set_review(False)
        self._message("")
        self.query_one("#dbt-run-options-select", Input).focus()

    @on(Button.Pressed, "#dbt-run-options-copy")
    async def _copy_command(self) -> None:
        run, options = self.reviewed, self.options
        if run is not None and options is not None:
            try:
                if await asyncio.to_thread(self.prepare, options) != run:
                    raise DbtError("The reviewed dbt command changed. Preview the selection again.")
                if not self.app.runs_panel.configuring(self):
                    return
                self.guard(run)
            except (DbtError, OSError) as exc:
                if self.app.runs_panel.configuring(self):
                    self._message(str(exc) if isinstance(exc, DbtError) else "Cannot read the reviewed dbt project.")
                return
            self.app.copy_to_clipboard(run.selection_command())
            self._message("CLI command copied for the same project environment. " +
                          ("--vars was omitted; supply its value privately." if run.vars_override else "No credentials copied."))

    @on(Button.Pressed, "#dbt-run-options-run")
    def _submit(self) -> None:
        if self.reviewed is not None and self.options is not None:
            try:
                self.guard(self.reviewed)
            except DbtError as exc:
                self._message(str(exc))
                return
            self.approved(self.options, self.reviewed)


class DbtFullRefreshConfirmScreen(DbtDialog):
    """Explicit review prompt before running dbt with --full-refresh."""

    AUTO_FOCUS = "#dbt-close"

    def __init__(
        self,
        command_label: str,
        target_label: str,
        path: str,
        *,
        upstream_incrementals: tuple[str, ...] = (),
    ) -> None:
        super().__init__()
        self.command_label = command_label
        self.target_label = target_label
        self.path = path
        self.upstream_incrementals = upstream_incrementals

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static(f"Confirm {self.command_label} with --full-refresh", markup=False)
            yield Static(f"Model: {self.path}", markup=False)
            yield Static(f"dbt target: {self.target_label}", markup=False)
            yield Static("WARNING: --full-refresh drops and rebuilds incremental tables from scratch. "
                         "Confirm this destructive rebuild before executing.", markup=False)
            if self.upstream_incrementals:
                names = ", ".join(self.upstream_incrementals[:10])
                if len(self.upstream_incrementals) > 10:
                    names += f" (+{len(self.upstream_incrementals) - 10} more)"
                yield Static(
                    f"BLAST RADIUS WARNING: Upstream incremental models caught in selection: {names}",
                    id="dbt-full-refresh-blast-radius",
                    markup=False,
                )
            with Horizontal(classes="dbt-buttons"):
                yield Button("Run with --full-refresh", id="dbt-confirm-full-refresh", variant="warning", compact=True)
                yield Button("Cancel", id="dbt-close", compact=True)

    @on(Button.Pressed, "#dbt-confirm-full-refresh")
    def _confirm(self) -> None:
        self.dismiss(True)


class DbtRunOperationScreen(DbtDialog):
    """Configure and review a dbt run-operation macro invocation with --args."""

    AUTO_FOCUS = "#dbt-op-macro"
    DEFAULT_CSS = """
    DbtRunOperationScreen .dbt-dialog { width: 88; }
    DbtRunOperationScreen #dbt-op-args, DbtRunOperationScreen #dbt-op-vars { height: 4; margin-top: 0; }
    """

    def __init__(self, macros: tuple[str, ...], target_label: str) -> None:
        super().__init__()
        self._macros = macros
        self._target_label = target_label

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static("dbt run-operation · Execute a project macro on the active target", markup=False)
            yield Static(f"Target: {self._target_label}", markup=False)
            yield Static("Macro name (e.g. my_macro or package.my_macro)", markup=False)
            yield Input(
                placeholder="Macro name",
                suggester=SuggestFromList(self._macros) if self._macros else None,
                id="dbt-op-macro",
                compact=True,
            )
            yield Static("Macro arguments (--args) · YAML mapping, e.g. {dry_run: true}. Do not enter secrets.", markup=False)
            yield DraftTextArea("", id="dbt-op-args")
            yield Static("Variable overrides (--vars) · optional YAML mapping", markup=False)
            yield DraftTextArea("", id="dbt-op-vars")
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Run operation", id="dbt-op-run", variant="primary", compact=True)
                yield Button("Cancel", id="dbt-close", compact=True)

    @on(Input.Submitted, "#dbt-op-macro")
    @on(Button.Pressed, "#dbt-op-run")
    def _submit(self) -> None:
        macro = self.query_one("#dbt-op-macro", Input).value.strip()
        args_text = self.query_one("#dbt-op-args", DraftTextArea).text.strip()
        vars_text = self.query_one("#dbt-op-vars", DraftTextArea).text.strip()
        if not macro:
            self._message("Enter a dbt macro name.")
            return
        try:
            if args_text:
                validate_run_vars(args_text)
            if vars_text:
                validate_run_vars(vars_text)
        except DbtError as exc:
            self._message(str(exc))
            return
        self.dismiss((macro, args_text, vars_text))


class DbtDepsScreen(DbtDialog):
    def __init__(self, run: DbtRun) -> None:
        super().__init__()
        self.plan = run

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dbt-dialog"):
            yield Static("Install dbt dependencies?")
            yield Static(f"Project: {self.plan.root}\nRuntime: {self.plan.runtime.label}\n"
                         f"Package directory (replaced): {self.plan.artifact_dir}\n"
                         "dbt deps can download code from registries or Git and write package-lock.yml. "
                         "Install only dependencies you trust. No database target is used.", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Cancel", id="dbt-close", compact=True)
                yield Button("Install packages", id="dbt-deps-install", variant="primary", compact=True)

    @on(Button.Pressed, "#dbt-deps-install")
    def _install(self) -> None:
        self.dismiss(self.plan)


class DbtPortScreen(DbtDialog):
    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static("Generate & Serve Documentation")
            yield Static("Generate from saved files without a warehouse connection. Serve on localhost only.")
            yield Input("8080", type="integer", placeholder="Port", id="dbt-docs-port")
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Generate & Serve", id="dbt-docs-start", variant="primary")
                yield Button("Close", id="dbt-close")

    @on(Button.Pressed, "#dbt-docs-start")
    @on(Input.Submitted, "#dbt-docs-port")
    def _start(self) -> None:
        value = self.query_one("#dbt-docs-port", Input).value
        if not value.isascii() or not value.isdecimal() or len(value) > 5 or not 1 <= int(value) <= 65535:
            self._message("Choose a port between 1 and 65535.")
        else:
            self.dismiss(int(value))


class DbtModelScreen(DbtDialog):
    DEFAULT_CSS = """
    DbtModelScreen #dbt-models { height: auto; max-height: 18; }
    """

    def __init__(self, paths: tuple[str, ...], *, test_folder: ArtifactFolder | None = None) -> None:
        super().__init__()
        self.paths = paths
        self.test_folder = test_folder

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static("Add new test · Select a model to open its test sheet" if self.test_folder else "Select a dbt model")
            if self.paths:
                yield OptionList(*(Option(Text(path), id=path) for path in self.paths), id="dbt-models", markup=False)
            else:
                yield Static("No indexed models. Add a model or refresh dbt Files.")
            with Horizontal(classes="dbt-buttons"):
                if self.test_folder:
                    yield Button("New SQL test…", id="dbt-new-sql-test", compact=True,
                                 tooltip="Create a standalone SQL test manually or with AI in this folder")
                yield Button("Close", id="dbt-close", compact=True)

    @on(Button.Pressed, "#dbt-new-sql-test")
    def _sql_test(self) -> None:
        self.dismiss(self.test_folder)

    @on(OptionList.OptionSelected, "#dbt-models")
    def _model(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_id)


class DbtDeleteFileScreen(DbtDialog):
    AUTO_FOCUS = "#dbt-close"
    DEFAULT_CSS = "DbtDeleteFileScreen OptionList { height: auto; max-height: 16; }"

    def __init__(self, ide: DataPugApp, home: str, path: str | None, *, kind: DeleteFileKind = "model") -> None:
        super().__init__()
        self.ide, self.home, self.path = ide, home, path
        self.kind: DeleteFileKind = kind
        self.delete_label = {"model": "Delete Model", "test": "Delete Test File", "file": "Delete File"}[kind]
        self.source = ide.session.source
        self.origin = ide._workspace_key, ide._document_identity
        self.plan: DbtFileDelete | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dbt-dialog"):
            yield Static(self.delete_label)
            yield Static(self.home, id="dbt-delete-path", markup=False)
            if self.path is None:
                yield OptionList(id="dbt-delete-files", markup=False)
            loading = {"model": "Loading model files…", "test": "Loading test files…", "file": "Loading project files…"}[self.kind]
            yield Static(loading if self.path is None else "", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Cancel", id="dbt-close")
                yield Button(self.delete_label, id="dbt-delete-confirm", variant="error", disabled=True)

    def _check_workspace(self) -> None:
        ide = self.ide
        if (ide._closing or not ide.session.dbt_enabled or ide.session.source is not self.source
                or ide.session.dbt_project_dir != self.home or ide._dbt_home != self.home
                or self.origin != (ide._workspace_key, ide._document_identity)
                or ide._workspace_key != ide.session.source_key() or ide.function_mode):
            raise DbtError(f"The workspace changed. Reopen {self.delete_label} in the intended project.")
        if ide.session.busy or ide.runs.busy:
            raise DbtError(f"Wait for the current operation to finish, then reopen {self.delete_label}.")

    async def on_mount(self) -> None:
        if self.path is not None:
            self._review(self.path)
            return
        try:
            self._check_workspace()
            paths = await asyncio.to_thread(lambda: deletable_files(DbtFiles(self.home), kind=self.kind))
            self._check_workspace()
        except (DbtError, OSError) as exc:
            self._message(str(exc))
            return
        picker = self.query_one(OptionList)
        picker.add_options(Option(Text(path), id=path) for path in paths)
        if paths:
            noun = "project" if self.kind == "file" else self.kind
            self._message(f"Select a {noun} file to review.")
            picker.focus()
        else:
            self._message({
                "model": "No SQL or Python models found under the configured model paths.",
                "test": "No SQL test files or standalone unit-test YAML files found in the configured project paths.",
                "file": "No deletable project files found in this dbt project.",
            }[self.kind])

    @on(OptionList.OptionSelected, "#dbt-delete-files")
    def _select_file(self, event: OptionList.OptionSelected) -> None:
        if event.option_id is not None and event.option_list.display:
            self._review(event.option_id)

    def _review(self, path: str) -> None:
        self.plan = None
        self.query_one("#dbt-delete-confirm", Button).disabled = True
        self.query_one("#dbt-delete-path", Static).update(str(Path(self.home) / path))
        try:
            self._check_workspace()
            self.plan = plan_file_delete(DbtFiles(self.home), path, kind=self.kind,
                                         dirty=self.ide._dbt_rename_dirty(self.home))
        except (DbtError, OSError) as exc:
            self._message(str(exc))
            return
        if self.path is None:
            self.query_one(OptionList).display = False
        self._message({
            "model": ("Permanently delete this local model file? Linked Pages are kept as unlinked drafts. "
                      "Properties, tests and downstream references are not updated. No database objects are dropped."),
            "test": ("Permanently delete this entire local test file, including every test defined in it? "
                     "Linked Pages are kept as unlinked drafts. Other files and references are not updated. "
                     "No tests are run and no database objects are changed."),
            "file": ("Permanently delete this local project file? Linked Pages are kept as unlinked drafts. "
                     "Other files and references are not updated. No database objects are changed."),
        }[self.kind])
        self.query_one("#dbt-delete-confirm", Button).disabled = False
        self.query_one("#dbt-close", Button).focus()

    @on(Button.Pressed, "#dbt-delete-confirm")
    def _delete(self) -> None:
        if self.plan is None:
            return
        ide, plan = self.ide, self.plan
        self.plan = None
        self.query_one("#dbt-delete-confirm", Button).disabled = True
        try:
            self._check_workspace()
            with ide.session.guard_dbt_files(self.home, plan.path):
                apply_file_delete(DbtFiles(self.home), plan, dirty=ide._dbt_rename_dirty(self.home))
                ide._finish_dbt_paths(self.home, {Path(plan.path): (None, plan.before)},
                                      f"Deleted {plan.path} · no database objects changed")
        except (DbtError, OSError) as exc:
            self._message(str(exc))
        else:
            self.dismiss(None)


class DbtDeleteFolderScreen(DbtDialog):
    AUTO_FOCUS = "#dbt-close"
    DEFAULT_CSS = """
    DbtDeleteFolderScreen #dbt-folders { height: auto; max-height: 16; }
    DbtDeleteFolderScreen #dbt-folder-contents { height: auto; max-height: 10; }
    """

    def __init__(self, ide: DataPugApp, home: str, path: str | None) -> None:
        super().__init__()
        self.ide, self.home, self.path = ide, home, path
        self.source = ide.session.source
        self.origin = ide._workspace_key, ide._document_identity
        self.plan: DbtFolderDelete | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dbt-dialog"):
            yield Static("Delete Folder")
            yield Static(self.home, id="dbt-delete-path", markup=False)
            if self.path is None:
                yield OptionList(id="dbt-folders", markup=False)
            contents_label = Static("", id="dbt-folder-contents-label", markup=False)
            contents_label.display = False
            yield contents_label
            contents = OptionList(id="dbt-folder-contents", markup=False)
            contents.display = False
            yield contents
            yield Static("Loading folders…" if self.path is None else "", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Cancel", id="dbt-close")
                yield Button("Delete Folder", id="dbt-delete-confirm", variant="error", disabled=True)

    def _check_workspace(self) -> None:
        ide = self.ide
        if (ide._closing or not ide.session.dbt_enabled or ide.session.source is not self.source
                or ide.session.dbt_project_dir != self.home or ide._dbt_home != self.home
                or self.origin != (ide._workspace_key, ide._document_identity)
                or ide._workspace_key != ide.session.source_key() or ide.function_mode):
            raise DbtError("The workspace changed. Reopen Delete Folder in the intended project.")
        if ide.session.busy or ide.runs.busy:
            raise DbtError("Wait for the current operation to finish, then reopen Delete Folder.")

    async def on_mount(self) -> None:
        if self.path is not None:
            self._review(self.path)
            return
        try:
            self._check_workspace()
            folders = await asyncio.to_thread(lambda: deletable_folders(DbtFiles(self.home)))
            self._check_workspace()
        except (DbtError, OSError) as exc:
            self._message(str(exc))
            return
        picker = self.query_one("#dbt-folders", OptionList)
        picker.add_options(Option(Text(f"{folder}/"), id=folder) for folder in folders)
        if folders:
            self._message("Select a folder to review.")
            picker.focus()
        else:
            self._message("No deletable subfolders found in this dbt project.")

    @on(OptionList.OptionSelected, "#dbt-folders")
    def _select_folder(self, event: OptionList.OptionSelected) -> None:
        if event.option_id is not None and event.option_list.display:
            self._review(event.option_id)

    def _review(self, path: str) -> None:
        self.query_one("#dbt-delete-path", Static).update(str(Path(self.home) / path))
        try:
            self._check_workspace()
            plan = plan_folder_delete(DbtFiles(self.home), path,
                                      dirty=self.ide._dbt_rename_dirty(self.home),
                                      occupied=self.ide._dbt_open_paths(self.home))
        except (DbtError, OSError) as exc:
            self._message(str(exc))
            return
        self.plan = plan
        if self.path is None:
            self.query_one("#dbt-folders", OptionList).display = False
        subfolders = [item.path for item in plan.directories if item.path != plan.path]
        file_parents = {parent.as_posix() for item in plan.files for parent in Path(item.path).parents}
        dir_parents = {Path(item.path).parent.as_posix() for item in plan.directories if item.path != plan.path}
        empty_subfolders = sorted(sub for sub in subfolders if sub not in file_parents and sub not in dir_parents)
        items = [*(item.path for item in plan.files), *(f"{sub}/ (empty)" for sub in empty_subfolders)]
        contents_label = self.query_one("#dbt-folder-contents-label", Static)
        contents = self.query_one("#dbt-folder-contents", OptionList)
        if items:
            parts = []
            if plan.files:
                parts.append(f"{len(plan.files)} file{'s' if len(plan.files) != 1 else ''}")
            if subfolders:
                parts.append(f"{len(subfolders)} subfolder{'s' if len(subfolders) != 1 else ''}")
            contents_label.update(f"Contents to delete ({', '.join(parts)}):")
            contents_label.display = True
            contents.clear_options()
            contents.add_options(Option(Text(item)) for item in items)
            contents.display = True
        else:
            contents_label.display = False
            contents.display = False
        if plan.files:
            self._message("Permanently delete this local folder and its listed files? Linked Pages are kept as unlinked drafts. "
                          "Properties, tests and downstream references elsewhere are not updated. No database objects are dropped.")
        elif subfolders:
            self._message("Permanently delete this empty local folder and its empty subfolders? "
                          "No files or database objects will be changed.")
        else:
            self._message("Permanently delete this empty local folder? No files or database objects will be changed.")
        self.query_one("#dbt-delete-confirm", Button).disabled = False
        self.query_one("#dbt-close", Button).focus()

    @on(Button.Pressed, "#dbt-delete-confirm")
    def _delete(self) -> None:
        if self.plan is None:
            return
        ide, plan = self.ide, self.plan
        self.plan = None
        self.query_one("#dbt-delete-confirm", Button).disabled = True
        try:
            self._check_workspace()
            file_paths = tuple(item.path for item in plan.files)
            with ide.session.guard_dbt_files(self.home, *file_paths, folders=(plan.path,)):
                apply_folder_delete(DbtFiles(self.home), plan,
                                    dirty=ide._dbt_rename_dirty(self.home),
                                    occupied=ide._dbt_open_paths(self.home))
                updates = {Path(item.path): (None, item.before) for item in plan.files}
                count = len(plan.files)
                detail = f" ({count} file{'s' if count != 1 else ''})" if count else ""
                ide._finish_dbt_paths(self.home, updates,
                                      f"Deleted folder {plan.path}/{detail} · no database objects changed")
        except (DbtError, OSError) as exc:
            self._message(str(exc))
        else:
            self.dismiss(None)


class DbtTestScreen(DbtDialog):
    DEFAULT_CSS = """
    DbtTestScreen .dbt-dialog { height: 24; }
    DbtTestScreen #dbt-test-editor { height: 1fr; min-height: 6; layers: base overlay; }
    DbtTestScreen #dbt-test-sql { height: 1fr; margin: 0; }
    DbtTestScreen #dbt-test-palette {
        layer: overlay; position: absolute; display: none;
        max-height: 12; text-wrap: nowrap; text-overflow: ellipsis;
    }
    DbtTestScreen #dbt-test-palette.open { display: block; }
    DbtTestScreen .completion-details {
        layer: overlay; position: absolute; display: none;
        background: $surface; color: $foreground; border: round $primary 65%;
        padding: 0 1; max-height: 8; overflow-y: auto; text-wrap: wrap;
    }
    """

    def __init__(self, session: Session, project: DbtFiles, model: DbtModel) -> None:
        super().__init__()
        self.session, self.project, self.model = session, project, model
        self.source = session.source
        self.dialect = self.source.dialect
        source_key, home = session.source_key(), str(project.root)
        drafts = {}
        for page in session.workspace["pages"]:
            link = page.get("dbt_file")
            if (page["source"] == source_key and link and link["project_dir"] == home
                    and link["path"] in {model.path, model.properties}
                    and file_revision(page["document"]) != link["revision"]):
                drafts[link["path"]] = page["document"]
        columns = model_columns(project, model, self.dialect, drafts)
        self.completion = DbtTestCompletion(model, project.name, self.dialect, columns,
                                            qualify_columns=session.completion_qualify_columns,
                                            auto_cte_from=session.completion_auto_from and session.completion_auto_cte_from)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static(f"Create a singular data test for {self.model.name}", markup=False)
            yield Input(placeholder="test_name or subfolder/test_name.sql", id="dbt-test-name")
            with FormEditorPane(id="dbt-test-editor"):
                editor = CompletionTextArea(f"select *\nfrom {model_ref(self.model)}\nwhere ", id="dbt-test-sql",
                                            show_line_numbers=True, dialect=self.dialect)
                editor.dbt_template = True
                editor.move_cursor((2, len("where ")))
                yield editor
                yield CommandPalette(self.session, local_completion=self.completion,
                                     id="dbt-test-palette", markup=False)
            yield Static("Return only failing rows. Ctrl+Space shows local SQL suggestions.",
                         id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Create Test", id="dbt-test-create", variant="primary")
                yield Button("Close", id="dbt-close")

    def action_cancel(self) -> None:
        palette = self.query_one(CommandPalette)
        if palette.is_open:
            palette.close()
        else:
            super().action_cancel()

    @on(Button.Pressed, "#dbt-test-create")
    def _create(self) -> None:
        try:
            if (not self.session.dbt_enabled or self.session.source is not self.source
                    or self.session.dbt_project_dir != str(self.project.root)):
                raise DbtError("The project or source changed. Reopen the data test dialog.")
            path = singular_test_destination(DbtFiles(self.project.root), self.query_one("#dbt-test-name", Input).value.strip())
            text = self.query_one("#dbt-test-sql", TextArea).text
            if text.strip().casefold().endswith("where"):
                raise DbtError("Add the failing-row predicate after WHERE.")
            body = singular_test(text, self.model, self.project.name, dialect=self.dialect)
        except (DbtError, OSError) as exc:
            self._message(str(exc))
        else:
            self.dismiss(DbtDraft(path, DbtFile("", ""), body))


def column_test_names(tests: dict[str, GenericTest]) -> tuple[str, ...]:
    return tuple(map(raw_test_name, test_choices(tests, True)))


@dataclass(frozen=True)
class ColumnTestChoice:
    name: str
    tests: dict[str, GenericTest]
    index: DbtIndex

    @property
    def needs_input(self) -> bool:
        signature = self.tests.get(self.name)
        return self.name in {'accepted_values', 'relationships'} or bool(signature and signature.required)


class ColumnTestEdit:
    """One model-bound plan and guarded save for both the dialog and the graph picker."""

    def __init__(self, ide: DataPugApp, home: str, model: DbtModel, choice: ColumnTestChoice | None) -> None:
        self.ide, self.home, self.model, self.choice = ide, home, model, choice
        self.source = ide.session.source
        self.workspace = ide._workspace_key

    def _build_test_entry(self, kind: str, raw: str, tests: dict[str, GenericTest]) -> str | dict:
        try:
            if kind in tests:
                name, options = edit_test(kind, raw, tests=tests)
                return {name: _yaml(options, Path(self.model.properties))} if options else name
            if kind == "accepted_values":
                return {kind: {"values": accepted_value_strings(raw)}}
        except YamlFormError as exc:
            raise DbtError(str(exc)) from exc
        if kind in {"not_null", "unique"}:
            return kind
        if kind == "relationships":
            if ":" not in raw:
                raise DbtError("Enter relationships target as target_model:target_column.")
            target_model, target_field = (part.strip() for part in raw.split(":", 1))
            if not target_model or not target_field:
                raise DbtError("Enter both target_model and target_column separated by ':'.")
            return {"relationships": {"to": f"ref('{target_model}')", "field": target_field}}
        raise DbtError("Choose a valid column test type.")

    def _check_current(self) -> None:
        ide = self.ide
        if (ide._closing or not ide.session.dbt_enabled or ide.session.source is not self.source
                or ide._workspace_key != self.workspace or ide.session.dbt_project_dir != self.home
                or ide._dbt_home != self.home):
            raise DbtError("The dbt workspace changed. Reopen Add Column Test.")
        if self.choice and (not ide.lineage.current or not ide.lineage.graph
                            or ide.lineage.graph.index is not self.choice.index):
            raise DbtError('Lineage changed. Reopen the column actions.')
        # Applying the edit refreshes linked Pages in every source workspace.
        target = Path(self.model.properties)
        if any(draft.dirty and Path(link["path"]) == target
               for _, link, draft in ide._dbt_page_drafts(self.home, all_sources=True)):
            raise DbtError(f"Save or reload unsaved edits in {self.model.properties} before adding a column test.")

        manager = ide.diff_controller.cached_manager(self.home)
        if ((manager and manager.is_locked(self.model.properties))
                or self.model.properties in ide.pending_edits.lineage_patches()):
            raise DbtError(f'Resolve pending changes in {self.model.properties} before adding a test.')

    def plan(self, column: str, kind: str, raw: str, tests: dict[str, GenericTest]) -> DbtDraft:
        self._check_current()
        if not column:
            raise DbtError('Enter a column name first.')
        test_entry = self._build_test_entry(kind, raw, tests)
        project = DbtFiles(self.home)
        before = project.read(self.model.properties, missing=True)
        if self.choice:
            index = self.choice.index
            path = self.model.path
            if not any(r.kind == 'model' and r.path == path and r.name == self.model.name
                       and r.version == self.model.version and r.properties_path in ('', self.model.properties)
                       for r in index.for_path(path)):
                raise DbtError('The model declaration changed. Refresh lineage and choose the test again.')
            authored = self.ide._dbt_project_drafts(self.home).get(path)
            if authored is None:
                authored = project.read(path).text
            indexed = self.model.properties in index.properties_paths
            if (authored != index.read(path) or indexed != bool(before.revision)
                    or indexed and before.text != index.read(self.model.properties)):
                raise DbtError('Model or properties changed. Refresh lineage and choose the test again.')
        return DbtDraft(self.model.properties, before, add_column_test(self.model, before, column, test_entry))

    def apply(self, draft: DbtDraft) -> None:
        self._check_current()
        with self.ide.session.guard_dbt_files(self.home, draft.path):
            saved = save_dbt_drafts(DbtFiles(self.home), (draft,))
            self.ide._finish_dbt_paths(self.home, {Path(draft.path): (draft.path, saved[draft.path])},
                                       f'Added column test in {draft.path} · nothing executed')


class DbtColumnTestScreen(DbtDialog):
    """Reviewed generic YAML column test addition, using the sheet's project signatures."""

    DEFAULT_CSS = """
    DbtColumnTestScreen .dbt-dialog { width: 80; max-width: 92%; height: auto; max-height: 90%; }
    DbtColumnTestScreen #dbt-coltest-diff { height: 10; margin: 1 0; }
    """

    def __init__(self, edit: ColumnTestEdit, columns: tuple[str, ...] = (),
                 *, initial_column: str = "") -> None:
        super().__init__()
        self.edit = edit
        self.ide, self.home, self.model = edit.ide, edit.home, edit.model
        self.columns = columns
        self.initial_column = initial_column
        self._tests = edit.choice.tests if edit.choice else {}
        self._draft: DbtDraft | None = None

    def _test_options(self) -> list[tuple[str, str]]:
        labels = {'accepted_values': 'accepted_values (comma-separated values)',
                  'relationships': 'relationships (target model & field)'}
        return [(labels.get(key, key), key) for key in column_test_names(self._tests)]

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dbt-dialog"):
            yield Static(f"Add Column Test · {self.model.name} ({self.model.properties})", markup=False)
            yield Static("Column name")
            col_input = Input(value=self.initial_column, placeholder="column_name", id="dbt-coltest-column")
            if self.columns:
                col_input.suggester = SuggestFromList(self.columns, case_sensitive=False)
            yield col_input
            yield Static("Test type")
            yield Select(
                self._test_options(),
                value=self.edit.choice.name if self.edit.choice else 'not_null',
                allow_blank=False,
                id="dbt-coltest-type",
            )
            yield Static(id='dbt-coltest-hint', markup=False)
            yield Input(placeholder="Values (e.g. pending,paid) or ref('model'):column", id="dbt-coltest-arg")
            diff_view = DraftTextArea(read_only=True, soft_wrap=False, id="dbt-coltest-diff")
            diff_view.display = False
            yield diff_view
            yield Static("Preview the YAML diff before applying. Nothing is executed.", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Preview YAML", id="dbt-coltest-preview", variant="primary", compact=True)
                yield Button("Apply", id="dbt-coltest-apply", variant="success", disabled=True, compact=True)
                yield Button("Singular SQL Test…", id="dbt-coltest-singular", compact=True)
                yield Button("Cancel", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        self._sync_arg_hint()
        if self.edit.choice:
            self.query_one('#dbt-coltest-arg', Input).focus()
            return
        if self.initial_column:
            self.query_one("#dbt-coltest-type", Select).focus()
        else:
            self.query_one("#dbt-coltest-column", Input).focus()
        self.run_worker(self._load_tests(), group='column-tests')

    async def _load_tests(self) -> None:
        ide = self.ide
        if not ide.session.dbt_enabled or ide._dbt_home != self.home:
            return
        tests = await asyncio.to_thread(discover_generic_tests, self.home, ide._dbt_project_drafts(self.home))
        if (not tests or not self.is_mounted or ide._closing or not ide.session.dbt_enabled
                or ide.session.source is not self.edit.source or ide._workspace_key != self.edit.workspace
                or ide._dbt_home != self.home):
            return
        self._tests = tests
        selector = self.query_one('#dbt-coltest-type', Select)
        selected = selector.value
        options = self._test_options()
        with selector.prevent(Select.Changed):
            selector.set_options(options)
            if any(key == selected for _, key in options):
                selector.value = selected
        if selected != selector.value or selected in self._tests:
            self._clear_preview()
        self._sync_arg_hint()

    def _sync_arg_hint(self) -> None:
        kind = str(self.query_one("#dbt-coltest-type", Select).value or "not_null")
        arg = self.query_one("#dbt-coltest-arg", Input)
        test = self._tests.get(kind)
        hint = self.query_one('#dbt-coltest-hint', Static)
        hint.display = bool(test and (test.required or test.optional))
        if test:
            hint.update(test.hint)
        if kind == "accepted_values":
            arg.display = True
            arg.placeholder = 'Double-quote values with commas, e.g. pending, "paid, in full"'
        elif kind == "relationships":
            arg.display = True
            arg.placeholder = 'customers.id' if test else 'target_model:target_column (e.g. stg_users:id)'
        elif test:
            arg.display = True
            arg.placeholder = test.hint or 'Optional details (e.g. config.severity=warn)'
        else:
            arg.display = False

    @on(Select.Changed, "#dbt-coltest-type")
    def _type_changed(self, event: Select.Changed) -> None:
        event.stop()
        self._clear_preview()
        self.query_one('#dbt-coltest-arg', Input).value = ''
        self._sync_arg_hint()

    @on(Input.Changed, '#dbt-coltest-column')
    @on(Input.Changed, '#dbt-coltest-arg')
    def _clear_preview(self) -> None:
        if self._draft is not None:
            self._draft = None
            self.query_one('#dbt-coltest-apply', Button).disabled = True
            self.query_one('#dbt-coltest-diff', DraftTextArea).display = False
            self._message('Preview the updated YAML before applying.')

    @on(Button.Pressed, "#dbt-coltest-preview")
    @on(Input.Submitted, "#dbt-coltest-column")
    @on(Input.Submitted, "#dbt-coltest-arg")
    def _preview(self) -> None:
        try:
            column = self.query_one('#dbt-coltest-column', Input).value.strip()
            kind = str(self.query_one('#dbt-coltest-type', Select).value)
            raw = self.query_one('#dbt-coltest-arg', Input).value.strip()
            self._draft = self.edit.plan(column, kind, raw, self._tests)
            before, after_text = self._draft.before, self._draft.text
            diff = "".join(unified_diff(
                before.text.splitlines(keepends=True),
                after_text.splitlines(keepends=True),
                fromfile=self.model.properties,
                tofile=self.model.properties,
            ))
            viewer = self.query_one("#dbt-coltest-diff", DraftTextArea)
            viewer.load_text(diff or "(no textual diff)")
            viewer.display = True
            self.query_one("#dbt-coltest-apply", Button).disabled = False
            self._message(f"Reviewed edit to {self.model.properties}. Apply writes to disk; nothing runs.")
        except (DbtError, OSError) as exc:
            self._draft = None
            self.query_one("#dbt-coltest-apply", Button).disabled = True
            self._message(str(exc))

    @on(Button.Pressed, "#dbt-coltest-apply")
    def _apply(self) -> None:
        if self._draft is None:
            return
        try:
            self.edit.apply(self._draft)
        except (DbtError, OSError) as exc:
            self._message(str(exc))
        else:
            self.dismiss(("applied", self._draft.path))

    @on(Button.Pressed, "#dbt-coltest-singular")
    def _singular(self) -> None:
        self.dismiss(("singular", self.model.path))


class DbtDiffScreen(DbtDialog):
    def __init__(self, path: str, diff: str) -> None:
        super().__init__()
        self.path, self.diff = path, diff

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog diff"):
            yield Static(f"Git Diff · {self.path}", markup=False)
            yield DraftTextArea(self.diff, read_only=True, soft_wrap=False, id="dbt-diff-text")
            yield Button("Close", id="dbt-close")


class DbtReferencesScreen(DbtDialog):
    DEFAULT_CSS = """
    DbtReferencesScreen #dbt-usage-list { height: auto; max-height: 24; }
    """

    def __init__(self, results: DbtReferences) -> None:
        super().__init__()
        self.results = results

    def compose(self) -> ComposeResult:
        results = self.results
        suffix = ' · some uses could not be verified' if results.limited else ''
        with Vertical(classes='dbt-dialog'):
            coverage = ' · partial' if results.limited else ''
            yield Static(f'References · {results.label} · {len(results.locations)} indexed{coverage}', markup=False)
            if results.locations:
                yield OptionList(*(Option(Text(f'{item.path}:{item.row + 1}:{item.column + 1}'
                                               + (f' · {item.detail}' if item.detail else '')))
                                   for item in results.locations), id='dbt-usage-list', markup=False)
                yield Static(f'Enter opens a reference{suffix}', markup=False)
            else:
                yield Static(f'No statically resolved references{suffix}', markup=False)
            yield Button('Close', id='dbt-close')

    @on(OptionList.OptionSelected, '#dbt-usage-list')
    def _choose(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.results.locations[event.option_index])


class DbtRenameScreen(DbtDialog):
    """Review every rewrite (and any file move) together before writing."""

    DEFAULT_CSS = """
    DbtRenameScreen #dbt-rename-diff { height: 1fr; min-height: 8; margin-bottom: 1; }
    """

    def __init__(self, ide: DataPugApp, home: str, path: str, *,
                 column_offset: int | None = None, column_name: str = "") -> None:
        super().__init__()
        self.ide, self.home, self.path = ide, home, path
        self.context = (ide._workspace_key, ide._document_identity, ide.editor.text)
        self.column_offset = column_offset
        self.column_name = column_name.strip()
        self.dialect = ide.editor.dialect
        self.dirty = ide._dbt_rename_dirty(home)
        self.plan: DbtRenamePlan | None = None
        self.working = False

    def compose(self) -> ComposeResult:
        is_column = self.column_offset is not None or bool(self.column_name)
        symbol = 'column' if is_column else 'model'
        heading = (
            f"Rename dbt column '{self.column_name}' · {self.path}"
            if self.column_name
            else f"Rename dbt {symbol} · {self.path}"
        )
        with Vertical(classes="dbt-dialog"):
            yield Static(heading, markup=False)
            yield Input(placeholder=f"New {symbol} name", id="dbt-rename-name")
            review = DraftTextArea(read_only=True, soft_wrap=False, id="dbt-rename-diff")
            review.display = False
            yield review
            yield Static("Preview the definition and reference edits before applying.", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Preview Rename", id="dbt-rename-submit", variant="primary")
                yield Button("Cancel", id="dbt-rename-cancel")

    @on(Button.Pressed, "#dbt-rename-cancel")
    def action_cancel(self) -> None:
        if not self.working:
            self.dismiss(None)

    def _current(self) -> bool:
        ide = self.ide
        return (ide.session.dbt_enabled and ide._dbt_home == self.home
                and (ide._workspace_key, ide._document_identity, ide.editor.text) == self.context
                and ide._dbt_rename_dirty(self.home) == self.dirty)

    @on(Button.Pressed, "#dbt-rename-submit")
    @on(Input.Submitted, "#dbt-rename-name")
    def _submit(self) -> None:
        if self.working or not self._current():
            return
        name = self.query_one(Input).value.strip()
        self.working = True
        for button in self.query(Button):
            button.disabled = True
        self.run_worker(self._review_or_apply(name), group="dbt-rename", exit_on_error=False)

    async def _review_or_apply(self, name: str) -> None:
        def preview():
            project = DbtFiles(self.home)
            if self.column_offset is None and not self.column_name:
                plan = plan_rename(project, self.path, name, dirty=self.dirty)
            else:
                rev = file_revision(self.context[2]) if self.column_offset is not None else None
                plan = plan_column_rename(
                    project, self.path, self.column_offset, name, dialect=self.dialect,
                    dirty=self.dirty, revision=rev, column_name=self.column_name,
                )
            diff = []
            for edit in plan.edits:
                diff.append(f"\n{edit.path} → {edit.destination}\n" if edit.path != edit.destination else f"\n{edit.path}\n")
                diff.extend(unified_diff(edit.before.text.splitlines(keepends=True), edit.text.splitlines(keepends=True),
                                         fromfile=edit.path, tofile=edit.destination))
            return plan, "".join(diff)

        try:
            if self.plan is None:
                self._message("Checking project references…")
                plan, diff = await asyncio.to_thread(preview)
                if not self._current():
                    self._message("The workspace or its drafts changed. Reopen rename.")
                    return
                self.plan = plan
                self.query_one(Input).display = False
                self.query_one(Vertical).add_class("diff")
                review = self.query_one("#dbt-rename-diff", TextArea)
                review.load_text(diff)
                review.display = True
                review.focus()
                self.query_one("#dbt-rename-submit", Button).label = "Apply Rename"
                self._message(f"Review {len(plan.edits)} file(s). Apply writes to disk; nothing runs.")
            else:
                self._message("Rechecking the reviewed files, then applying…")
                plan = self.plan
                saved = await asyncio.to_thread(lambda: apply_rename(DbtFiles(self.home), plan))
                self.ide.finish_dbt_rename(self.home, plan, saved)
                self.dismiss(None)
        except (DbtError, OSError) as exc:
            self._message(str(exc))
        finally:
            self.working = False
            for button in self.query(Button):
                button.disabled = False


class DbtFilesTree(Tree):
    """Delete applies to the highlighted project file or folder in dbt → Files."""

    BINDINGS = [Binding("delete", "delete_selected", "Delete file or folder", show=False, id="dbt_tree_delete_folder")]

    class DeleteRequested(Message):
        def __init__(self, tree: DbtFilesTree, node: TreeNode) -> None:
            super().__init__()
            self.tree = tree
            self.node = node

        @property
        def control(self) -> DbtFilesTree:
            return self.tree

    def action_delete_selected(self) -> None:
        if self.cursor_node is not None:
            self.post_message(self.DeleteRequested(self, self.cursor_node))


class DbtExplorer(Vertical):
    """Display project paths and explicit dbt actions in the shared explorer."""

    _TESTS_NODE = ("group", "tests")

    def __init__(self, ide: DataPugApp, **kwargs) -> None:
        super().__init__(**kwargs)
        self.ide = ide
        self.home: str | None = None
        self.workspace: str | None = None
        self.model_paths: frozenset[str] = frozenset()
        self.singular_test_paths: frozenset[str] = frozenset()
        self._folder_nodes: dict[ArtifactFolder, TreeNode] = {}
        self._actions_node: TreeNode | None = None
        self._status_warning: str = ""
        self._files_worker = None
        self.docs = DbtDocs()

    def compose(self) -> ComposeResult:
        with TabbedContent(initial="dbt-panel-files", id="dbt-panels"):
            with TabPane("Files", id="dbt-panel-files"):
                with Horizontal(classes="dbt-explorer-actions"):
                    yield Button("Project Home", id="dbt-home", compact=True)
                    yield Button("Refresh", id="dbt-refresh", compact=True,
                                 tooltip="Reload project files and native or SQLite dbt catalog metadata")
                yield Button("Base: HEAD", id="dbt-diff-baseline", compact=True,
                             tooltip="Active diff baseline or branch compare — click to set baseline (e.g. main) or compare refs")
                yield DbtFilesTree("dbt", id="dbt-tree")
                yield Static("", id="dbt-explorer-status", markup=False)
            with TabPane("Lineage", id="dbt-panel-lineage"):
                yield DbtLineage(self.ide)
            with TabPane("Problems", id="dbt-panel-problems"):
                yield DbtProblems(self.ide)

    def refresh_project(self, *, force: bool = False) -> None:
        home = self.ide.session.dbt_project_dir if self.ide.session.dbt_enabled else ""
        workspace = self.ide.session.source_key()
        if force:
            self.ide.git_badge.request_status()
        same = (home, workspace) == (self.home, self.workspace)
        if same and not force:
            return
        if not same and self.home:
            self.run_worker(self.docs.stop(), group="dbt-docs-stop", exit_on_error=False)
        tree = self.query_one("#dbt-tree", Tree)
        self.home, self.workspace = home, workspace
        if not same:
            self.model_paths = frozenset()
            self.singular_test_paths = frozenset()
            self._folder_nodes.clear()
            self._actions_node = self._reset_tree(tree, home)
        self.query_one("#dbt-explorer-status", Static).update("Loading files…" if home else "Open a project home to browse dbt files.")
        if home:
            self._files_worker = self.run_worker(partial(self._populate, home, workspace, refresh=same),
                                                 group="dbt-files", exclusive=True, exit_on_error=False)

    _PROJECT_ACTIONS = (
        ("dbt-home", "Project Home"), ("new-file", "New File"), ("new-model", "New Model"),
        ("dbt-delete-file", "Delete File"), ("dbt-delete-model", "Delete Model"),
        ("dbt-delete-folder", "Delete Folder"), ("dbt-delete-test-file", "Delete Test File"),
        ("test", "Create Data Test"), ("dbt-move-model", "Move Model"), ("vars", "Edit Project Variables"),
        ("exposures", "Exposures…"), ("new-exposure", "New Exposure…"),
        ("format-project", "Format Project"), ("document-project", "Document Project"),
        ("lineage", "Project Lineage"), ("branch-compare", "Diff Baseline / Branch Compare…"),
        ("compile-project", "Compile Project"), ("debug", "Debug dbt Connection"),
        ("source-freshness", "Check Source Freshness"), ("run-operation", "Run Operation (Macro)…"),
        ("seed", "Run dbt Seed"), ("snapshot", "Run dbt Snapshot"),
        ("deps", "Install dbt Packages (deps)"), ("results", "Show dbt Runs"),
        ("terminal-command", "Run Terminal Command / Task…"),
        ("project-search", "Search & Replace in Project…"),
        ("docs", "Generate & Serve Documentation"), ("stop-docs", "Stop Documentation Server"),
    )
    _TREE_ACTIONS = sorted((*_PROJECT_ACTIONS, ("reload", "Reload File from Disk"), ("rename", "Rename Open Model"),
                            ("unit-test", "Create Unit Test for This Model"), ("run-unit-test", "Run Unit Test at Cursor"),
                            ("selection", "Preview & Run dbt Selection")), key=lambda action: action[1].casefold())

    def project_action_items(self):
        ide = self.ide
        if (not ide.session.dbt_enabled or not self.home or self.home != ide.session.dbt_project_dir
                or self.home != ide._dbt_home or self.workspace != ide.session.source_key()):
            return
        for key, label in self._PROJECT_ACTIONS:
            enabled = ide.runs.available if key == "results" else not ide.session.busy
            if key in {"dbt-delete-file", "dbt-delete-model", "dbt-delete-test-file", "dbt-delete-folder"}:
                enabled = enabled and not ide.runs.busy
            yield key, label, enabled, partial(self._select_action, key)
        if not ide.diff_controller.is_real_git_project(self.home):
            yield "init-git", "Initialize Git Repository…", not ide.session.busy, partial(ide.diff_controller.open_init_git, self.home)

    @classmethod
    def _reset_tree(cls, tree: Tree, home: str, *, actions_open: bool = False) -> TreeNode | None:
        tree.move_cursor(None)
        tree.clear()
        tree.root.set_label(Text(Path(home).name if home else "No dbt project open"))
        actions = None
        if home:
            actions = tree.root.add("Actions", data="actions", expand=actions_open)
            for key, label in cls._TREE_ACTIONS:
                actions.add_leaf(label, data=("action", key))
        tree.root.expand()
        return actions

    @staticmethod
    def _expanded(node):
        for child in node.children:
            if child.is_expanded:
                yield child
                yield from DbtExplorer._expanded(child)

    def _add_folder_action(self, node: TreeNode, folder: ArtifactFolder) -> None:
        self._folder_nodes[folder] = node
        node.add_leaf(f"Add new {folder.kind}", data=folder)

    def file_created(self, folder: ArtifactFolder, path: str) -> None:
        """Publish the new leaf in place, without moving focus out of its editor."""
        parent = self._folder_nodes.get(folder)
        if parent is None or self._files_worker is not None and not self._files_worker.is_finished:
            # An older in-flight directory listing must not erase the newly published file.
            self.refresh_project(force=True)
            return
        self.ide.git_badge.request_status()
        relative = Path(path)
        key = folder.path
        for part in relative.parent.relative_to(key).parts:
            key /= part
            child = ArtifactFolder(folder.kind, key)
            if child not in self._folder_nodes:
                node = next((item for item in parent.children if item.data == key.as_posix()), None)
                self._add_folder_action(node or parent.add(Text(part), data=key.as_posix()), child)
            parent = self._folder_nodes[child]
        data = ("file", path)
        leaf = next((item for item in parent.children if item.data == data), None)
        if leaf is None:
            leaf = parent.add_leaf(self._file_node_label(path), data=data)
        while parent is not None:
            parent.expand()
            parent = parent.parent
        tree = self.query_one("#dbt-tree", Tree)
        tree.call_after_refresh(tree.move_cursor, leaf)
        if folder.kind == "model":
            self.model_paths |= {path}
        elif folder.kind == "test":
            # Creation already checked test roots, extension, reserved directories
            # and ignore rules. A nested project still owns its own tests.
            home = Path(self.ide.session.dbt_project_dir)
            if not any((home / parent / "dbt_project.yml").exists() for parent in relative.parents if parent.parts):
                self.singular_test_paths |= {path}
        self.ide._sync_dbt_controls()

    async def _populate(self, home: str, workspace: str, *, refresh: bool) -> None:
        def read_project():
            project = DbtFiles(home)
            roots = {}
            warning = project.config_error
            if not warning:
                for kind, setting in ARTIFACT_ROOTS.items():
                    try:
                        configured = []
                        for directory in project.directories(*setting):
                            relative = directory.relative_to(project.root)
                            can_be_missing = kind in {"model", "test", "macro"}
                            if project._visible(directory / "_") and (directory.is_dir() or can_be_missing and not directory.exists()):
                                configured.append(relative)
                        roots[kind] = tuple(dict.fromkeys(configured))
                    except DbtError as exc:
                        warning = warning or str(exc)
            folders: set[Path] = set()
            paths = project.paths(folders_out=folders)
            targets = {}
            for kind, directories in roots.items():
                configured = set(directories)
                targets[kind] = configured | {folder for folder in folders if not configured.isdisjoint(folder.parents)}
            singular_tests = set()
            if test_dirs := targets.get("test"):
                nested = {Path(p).parent for p in paths if p.endswith("/dbt_project.yml")}
                try:
                    ignored = DbtIgnore(project)
                    for value in paths:
                        path = Path(value)
                        if (path.suffix.lower() == ".sql" and path.parent in test_dirs
                                and not reserved_test_directory(path.parent, roots["test"])
                                and nested.isdisjoint(path.parents) and not ignored.match_file(value)):
                            singular_tests.add(value)
                except DbtError as exc:
                    singular_tests.clear()
                    warning = warning or str(exc)
            return paths, roots, targets, warning, frozenset(singular_tests)

        status = self.query_one("#dbt-explorer-status", Static)
        try:
            paths, roots, targets, warning, singular_tests = await asyncio.to_thread(read_project)
        except (DbtError, OSError) as exc:
            if (home, workspace) == (self.home, self.workspace):
                self.singular_test_paths = frozenset()
                self.ide._sync_query_toolbar()
                status.update(str(exc))
            return
        if (home, workspace) != (self.home, self.workspace):
            return
        tree = self.query_one("#dbt-tree", Tree)
        expanded: set[str] = set()
        tests_expanded = True
        cursor = tree.cursor_node if refresh else None
        if refresh:
            # Keep the old tree usable during the read. Capture navigation at publication, not request time.
            expanded = {node.data for node in self._expanded(tree.root) if isinstance(node.data, str)}
            tests_expanded = next((node.is_expanded or not node.children for node in tree.root.children
                                   if node.data == self._TESTS_NODE), True)
            root_open = tree.root.is_expanded
            self._actions_node = self._reset_tree(tree, home, actions_open="actions" in expanded)
            if not root_open:
                tree.root.collapse()

        self._folder_nodes.clear()

        def add_files(root, paths: list[str], kinds, prefix: Path = Path()) -> None:
            folders = {prefix: root}

            def directory_node(directory: Path) -> TreeNode:
                if directory in folders:
                    return folders[directory]
                parent = root
                key = prefix
                for folder in directory.relative_to(prefix).parts:
                    key /= folder
                    if key not in folders:
                        folders[key] = parent.add(Text(folder), data=key.as_posix(), expand=key.as_posix() in expanded)
                    parent = folders[key]
                return parent

            for kind in kinds:
                for directory in sorted(targets.get(kind, ())):
                    if kind == "test" and reserved_test_directory(directory, roots[kind]):
                        continue
                    self._add_folder_action(directory_node(directory), ArtifactFolder(kind, directory))
            for path in paths:
                relative = Path(path)
                directory_node(relative.parent).add_leaf(self._file_node_label(path), data=("file", path))

        test_roots = roots.get("test", ())
        files, tests = [], []
        models = set()
        for path in paths:
            relative = Path(path)
            if relative.suffix.lower() in {".sql", ".py"} and relative.parent in targets.get("model", ()):
                models.add(path)
            if relative.parent in targets.get("test", ()) and (
                relative.suffix.lower() == ".sql" or relative.parts[0] == "tests"
            ):
                tests.append(path)
            else:
                files.append(path)
        add_files(tree.root, files, ("model", "macro", "analysis", "snapshot", "seed"))
        if test_roots:
            model_folders = {path.parts[0] for path in roots.get("model", ()) if path.parts}
            after = next((node for node in reversed(tree.root.children) if isinstance(node.data, str)
                          and node.data in model_folders), None)
            node = tree.root.add("tests", data=self._TESTS_NODE, expand=tests_expanded, after=after)
            # With one test root, show its contents directly. With multiple
            # roots, keep project-relative folders to distinguish same-name tests.
            add_files(node, tests, ("test",), test_roots[0] if len(test_roots) == 1 else Path())
        if cursor is not None:
            for line in range(tree.last_line + 1):
                node = tree.get_node_at_line(line)
                if node is not None and node.data == cursor.data:
                    tree.move_cursor(node)  # Selecting the node would reopen its file or run its action.
                    break
        self._status_warning = warning
        self.refresh_status_hint()
        self.model_paths = frozenset(models)
        self.singular_test_paths = singular_tests
        self.ide._sync_dbt_controls()
        self.ide.ai_panel.target_changed()
        self.refresh_badges()

    def _file_node_label(self, path: str, badges: WorkspaceModelBadges | None = None) -> Text:
        label = Text(Path(path).name)
        snapshot = badges if badges is not None else getattr(self.ide, "model_badges", None)
        if snapshot is not None and snapshot.enabled:
            file_badges = snapshot.for_file(path)
            if file_badges.any:
                label.append("  ")
                label.append_text(file_badges.rich_text())
        return label

    def refresh_badges(self, badges: WorkspaceModelBadges | None = None) -> None:
        if not self.is_mounted:
            return
        baseline_btn = self.query_one("#dbt-diff-baseline", Button)
        active = bool(self.home and self.ide.session.dbt_enabled)
        baseline_btn.display = active
        if active:
            baseline_btn.label = self.ide.diff_controller.baseline_button_label(self.home)
        snapshot = badges if badges is not None else getattr(self.ide, "model_badges", None)
        tree = self.query_one("#dbt-tree", Tree)
        stack = list(tree.root.children)
        while stack:
            node = stack.pop()
            if isinstance(node.data, tuple) and len(node.data) == 2 and node.data[0] == "file":
                new_label = self._file_node_label(node.data[1], snapshot)
                if node.label != new_label:
                    node.set_label(new_label)
            elif node.children:
                stack.extend(node.children)

    def refresh_status_hint(self) -> None:
        if not self.home:
            return
        first_binding = DbtFilesTree.BINDINGS[0]
        default_delete_key = first_binding.key if isinstance(first_binding, Binding) else first_binding[0]
        delete_key = key_label(self.ide.session.keybindings.get("dbt_tree_delete_folder", default_delete_key))
        self.query_one("#dbt-explorer-status", Static).update(
            self._status_warning or f"Enter open · {delete_key} delete file/folder · Ctrl+click / F12 follow dbt references"
        )

    @on(Button.Pressed, "#dbt-diff-baseline")
    def _diff_baseline(self) -> None:
        if not self.ide.session.dbt_enabled:
            return
        self.ide.diff_controller.open_branch_compare()

    @on(Button.Pressed, "#dbt-home")
    def _home(self) -> None:
        if not self.ide.session.dbt_enabled:
            return
        self.app.push_screen(DBTScreen(self.ide), lambda path: self.ide.show_dbt_explorer() if path else None)

    @on(Button.Pressed, "#dbt-refresh")
    def _refresh(self) -> None:
        if not self.ide.session.dbt_enabled:
            return
        self.refresh_project(force=True)
        self.ide.dbt_authoring.invalidate()
        if self.ide.session.source_connected():
            self.ide.action_refresh_schema()

    @on(TabbedContent.TabActivated, "#dbt-panels")
    def _panel_changed(self) -> None:
        self.ide.dbt_authoring.request()

    @on(DbtFilesTree.DeleteRequested, "#dbt-tree")
    def _delete_folder_requested(self, event: DbtFilesTree.DeleteRequested) -> None:
        if (not self.ide.session.dbt_enabled or self.home != self.ide.session.dbt_project_dir
                or self.workspace != self.ide.session.source_key()):
            return
        node = event.node
        if node is self._actions_node or node is event.tree.root:
            return
        if node.data == self._TESTS_NODE:
            self.ide._set_status("Configured dbt root folders cannot be deleted.")
            return
        if isinstance(node.data, str):
            self.ide.action_dbt_delete_folder(node.data)
        elif isinstance(node.data, tuple) and len(node.data) == 2 and node.data[0] == "file":
            self.ide.action_dbt_delete_file(node.data[1])

    @on(Tree.NodeSelected, "#dbt-tree")
    def _select(self, event: Tree.NodeSelected) -> None:
        if (self.ide._closing or self.ide._modal_open() or not self.ide.session.dbt_enabled
                or not self.home or self.home != self.ide.session.dbt_project_dir
                or self.workspace != self.ide._workspace_key or self.workspace != self.ide.session.source_key()):
            return
        # NodeSelected can outlive a tree reset. Its relative path must never be
        # interpreted against a different source's or project's new root.
        root = event.node
        while root.parent is not None:
            root = root.parent
        if root is not event.control.root:
            return
        if isinstance(event.node.data, ArtifactFolder):
            self.ide.action_new_dbt_file(folder=event.node.data)
            return
        if not isinstance(event.node.data, tuple):
            return
        kind, value = event.node.data
        if kind == "file":
            self.ide.open_dbt_file(self.home, value)
        elif kind == "action":
            self._select_action(value)

    def _select_action(self, value: str) -> None:
        if value == "dbt-home":
            self._home()
        elif self.ide._dbt_home != self.ide.session.dbt_project_dir:
            self.ide._set_status("Open a file from this workspace's configured dbt project first.")
        elif value == "lineage":
            self.ide.action_dbt_lineage()
        elif value == "branch-compare":
            self.ide.diff_controller.open_branch_compare()
        elif value == "stop-docs":
            self.run_worker(self._stop_docs(), group="dbt-docs-stop", exit_on_error=False)
        elif value == "docs":
            self._docs()
        elif value in {"new-file", "new-model"}:
            self.ide.action_new_dbt_file(model=value == "new-model")
        elif value == "test":
            self.ide.action_create_dbt_test()
        elif value == "unit-test":
            self.ide.action_create_dbt_unit_test()
        elif value == "run-unit-test":
            self.ide.action_run_dbt_unit_test()
        elif value == "reload":
            self.ide.reload_dbt_file()
        elif value == "dbt-move-model":
            self.ide._dispatch_command(value)
        elif value == "dbt-delete-file":
            self.ide.action_dbt_delete_file()
        elif value == "dbt-delete-model":
            self.ide.action_dbt_delete_model()
        elif value == "dbt-delete-test-file":
            self.ide.action_dbt_delete_test_file()
        elif value == "dbt-delete-folder":
            self.ide.action_dbt_delete_folder()
        elif value == "rename":
            self.ide.action_dbt_rename()
        elif value in {"format-project", "document-project"}:
            self.ide.review_project_maintenance(document=value == "document-project")
        elif value == "compile-project":
            self.ide.action_dbt_compile_project()
        elif value == "debug":
            self.ide.action_dbt_debug()
        elif value == "source-freshness":
            self.ide.action_dbt_source_freshness()
        elif value == "run-operation":
            self.ide.action_dbt_run_operation()
        elif value == "seed":
            self.ide.action_dbt_seed()
        elif value == "snapshot":
            self.ide.action_dbt_snapshot()
        elif value == "selection":
            self.ide.action_dbt_selection()
        elif value == "deps":
            self.ide.action_dbt_deps()
        elif value == "results":
            self.ide.action_dbt_results()
        elif value == "terminal-command":
            self.ide.action_run_terminal_command()
        elif value == "project-search":
            self.ide.action_project_search()
        elif value == "vars":
            self.ide.action_dbt_vars()
        elif value == "exposures":
            self.ide.action_dbt_exposures()
        elif value == "new-exposure":
            self.ide.action_dbt_new_exposure()

    def _docs(self) -> None:
        home = self.ide.session.dbt_project_dir
        workspace = self.ide.session.source_key()
        if not home:
            self.ide._set_status("Open a dbt project home first")
            return

        def start(port: int | None) -> None:
            if port is not None and (home, workspace) == (self.home, self.workspace) and self.ide.session.dbt_enabled:
                self.ide._flush_workspace()
                self.run_worker(self._serve(home, workspace, port), group="dbt-docs", exit_on_error=False)

        self.app.push_screen(DbtPortScreen(), start)

    async def _serve(self, home: str, workspace: str, port: int) -> None:
        if (home, workspace) != (self.home, self.workspace) or not self.ide.session.dbt_enabled:
            return
        self.ide._set_status("Generating documentation from saved project files…")
        try:
            url = await self.docs.start(DbtFiles(home), port)
        except (DbtError, OSError) as exc:
            if (home, workspace) == (self.home, self.workspace):
                self.ide._set_status(str(exc))
        else:
            if (home, workspace) == (self.home, self.workspace) and self.ide.session.dbt_enabled:
                self.ide._set_status(f"dbt docs: {url} · Stop Documentation Server in dbt Actions")
            else:
                await self.docs.stop()

    async def _stop_docs(self) -> None:
        await self.docs.stop()
        self.ide._set_status("dbt documentation stopped")

    async def show_diff(self, home: str, path: str, draft: str, page_id: str) -> None:
        try:
            diff = await asyncio.to_thread(lambda: git_diff(DbtFiles(home), path, draft))
        except (DbtError, OSError) as exc:
            self.ide._set_status(str(exc))
            return
        if self.ide.session.dbt_enabled and not self.ide._modal_open() and page_id == self.ide._document_identity:
            self.app.push_screen(DbtDiffScreen(path, diff))

    async def on_unmount(self) -> None:
        await self.docs.stop()
