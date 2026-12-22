"""Command runner modal with workspace-aware dbt CLI IntelliSense, history, and task trust."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Input, OptionList, Select, Static, Switch
from textual.widgets.option_list import Option

from datapug.command_runner import (
    CommandMode,
    CommandRunnerError,
    CommandSpec,
    ProjectTask,
    default_interactive_shell,
    discover_project_tasks,
    parse_custom_command,
    resolve_dbt_command_context,
)
from datapug.extensions import get_dbt_extension
from .dialogs import ModalDialog as DbtDialog

if TYPE_CHECKING:
    from .app import DataPugApp


def _cli_mod() -> Any | None:
    ext = get_dbt_extension()
    return ext.cli_completion_module() if ext is not None else None


@dataclass(frozen=True, slots=True)
class CommandLaunch:
    """Validated command submission from CommandRunnerScreen."""

    raw_command: str
    spec: CommandSpec
    parsed_dbt: Any = None


class TaskTrustScreen(DbtDialog):
    """Explicit trust prompt gating project-defined tasks before execution."""

    AUTO_FOCUS = "#task-trust-cancel"
    DEFAULT_CSS = """
    TaskTrustScreen .dbt-dialog { width: 84; }
    TaskTrustScreen .trust-detail { color: $text-muted; margin-bottom: 1; }
    """

    def __init__(self, spec: CommandSpec) -> None:
        super().__init__()
        self.spec = spec

    def compose(self) -> ComposeResult:
        cmd_str = " ".join(self.spec.argv)
        fp_short = self.spec.trust_fingerprint[:16] if self.spec.trust_fingerprint else "unhashed"
        with Vertical(classes="dbt-dialog"):
            yield Static("Trust project-defined task before running?", markup=False)
            yield Static(f"Source: {self.spec.source_file or 'project configuration'}", classes="trust-detail", markup=False)
            yield Static(f"Command: {cmd_str}", markup=False)
            yield Static(f"Working directory: {self.spec.cwd}", classes="trust-detail", markup=False)
            yield Static(f"Mode: {'Interactive terminal handoff' if self.spec.mode == 'interactive' else 'Non-interactive streamed run'}",
                         classes="trust-detail", markup=False)
            yield Static(f"Definition fingerprint: {fp_short}… (trust automatically invalidates if the file changes)",
                         classes="trust-detail", markup=False)
            yield Static("Project-defined tasks can execute arbitrary commands, modify files, or access credentials. "
                         "Only trust repositories you recognize.", classes="trust-detail", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Trust once", id="task-trust-once", variant="primary", compact=True)
                yield Button("Trust for workspace", id="task-trust-workspace", variant="success", compact=True)
                yield Button("Cancel", id="task-trust-cancel", compact=True)

    @on(Button.Pressed, "#task-trust-once")
    def _once(self) -> None:
        self.dismiss("once")

    @on(Button.Pressed, "#task-trust-workspace")
    def _workspace(self) -> None:
        self.dismiss("workspace")

    @on(Button.Pressed, "#task-trust-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class _CliCompletionList(OptionList):
    """Unfocusable IntelliSense option list that clicks cleanly without stealing input focus."""

    can_focus = False

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if isinstance(self.screen, CommandRunnerScreen):
            self.screen.query_one("#cmd-input", Input).focus()
        event.stop()


class _CommandInput(Input):
    """Input that intercepts IntelliSense/history navigation before Input/Screen default bindings."""

    def on_key(self, event: events.Key) -> None:
        screen = self.screen
        if isinstance(screen, CommandRunnerScreen) and screen._handle_input_key(event):
            event.stop()
            event.prevent_default()


class CommandRunnerScreen(DbtDialog):
    """Run dbt CLI commands with live workspace IntelliSense or terminal tasks in Runs/shell."""

    AUTO_FOCUS = "#cmd-input"
    BINDINGS = [
        Binding("escape", "cancel", "Close"),
        Binding("ctrl+enter", "force_run", "Run command", show=False, priority=True),
        Binding("ctrl+space", "trigger_completion", "IntelliSense", show=False, priority=True),
    ]
    DEFAULT_CSS = """
    CommandRunnerScreen .dbt-dialog { width: 98; height: 86%; padding: 1 2; }
    CommandRunnerScreen #cmd-title { text-style: bold; margin-bottom: 0; }
    CommandRunnerScreen #cmd-env-summary { color: $text-muted; margin-bottom: 1; }
    CommandRunnerScreen #cmd-input { margin-bottom: 0; }
    CommandRunnerScreen #cmd-preview { height: auto; padding: 0 1; margin-bottom: 1; color: $text-muted; }
    CommandRunnerScreen #cmd-preview.preview-ok { color: $success; }
    CommandRunnerScreen #cmd-preview.preview-warn { color: $warning; }
    CommandRunnerScreen #cmd-preview.preview-error { color: $error; text-style: bold; }
    CommandRunnerScreen #cmd-completions {
        display: none; height: 1fr; min-height: 5; margin-bottom: 0;
        border: round $primary 65%; background: $surface;
    }
    CommandRunnerScreen #cmd-tasks { height: 1fr; min-height: 5; margin-bottom: 0; }
    CommandRunnerScreen #cmd-hint { color: $text-muted; margin-bottom: 1; height: auto; }
    CommandRunnerScreen .cmd-row { height: auto; margin-bottom: 0; }
    CommandRunnerScreen .cmd-row Select { width: 1fr; margin-right: 1; }
    CommandRunnerScreen #cmd-pause-row { height: 1; margin-top: 1; margin-bottom: 0; }
    CommandRunnerScreen #cmd-pause-label { width: auto; padding: 0 1; color: $text-muted; }
    CommandRunnerScreen #dbt-message { margin-bottom: 0; }
    """

    def __init__(
        self,
        ide: DataPugApp,
        *,
        project_root: Path | None,
        repo_root: Path | None,
        initial_command: str = "",
        initial_mode: CommandMode = "non_interactive",
        history: tuple[str, ...] = (),
    ) -> None:
        super().__init__()
        self.ide = ide
        self.project_root = project_root
        self.repo_root = repo_root
        self._initial_command = initial_command
        self._initial_mode: CommandMode = initial_mode
        self._history: tuple[str, ...] = history
        self._history_index: int | None = None
        self._history_draft = ""
        self._tasks: tuple[ProjectTask, ...] = ()
        self._selected_task: ProjectTask | None = None
        self._dbt_ctx: Any = None
        self._runtime_label = ""
        self._completions: tuple[Any, ...] = ()
        self._completions_open = False
        self._completion_navigated = False
        self._programmatic_edit = False

    def _dbt_home(self) -> Path | None:
        if not self.ide.session.dbt_enabled or _cli_mod() is None:
            return None
        home = self.ide._dbt_home or self.ide.session.dbt_project_dir
        if home:
            candidate = Path(home)
            if candidate.is_dir():
                return candidate
        return None

    def _cwd_options(self) -> list[tuple[str, str]]:
        options: list[tuple[str, str]] = []
        seen: set[str] = set()
        if self.project_root and self.project_root.is_dir():
            p = str(self.project_root.resolve())
            seen.add(p)
            options.append((f"Project: {self.project_root.name} ({p})", p))
        if self.repo_root and self.repo_root.is_dir():
            r = str(self.repo_root.resolve())
            if r not in seen:
                seen.add(r)
                options.append((f"Git repo: {self.repo_root.name} ({r})", r))
        if not options:
            cwd = str(Path.cwd().resolve())
            options.append((f"Current dir ({cwd})", cwd))
        return options

    def _builtin_tasks(self, default_cwd: Path) -> tuple[ProjectTask, ...]:
        shell_argv = default_interactive_shell()
        shell_name = Path(shell_argv[0]).name
        return (
            ProjectTask(
                id="builtin:shell",
                name=f"Interactive terminal shell ({shell_name})",
                argv=shell_argv,
                cwd=default_cwd,
                mode="interactive",
                description="Commands entered inside the shell are not checked by DataPug's dbt execution protection.",
                project_defined=False,
            ),
            ProjectTask(
                id="builtin:git-status",
                name="git status",
                argv=("git", "status"),
                cwd=self.repo_root or default_cwd,
                mode="non_interactive",
                description="Stream repository status in the Runs panel",
                project_defined=False,
            ),
        )

    def compose(self) -> ComposeResult:
        cwd_opts = self._cwd_options()
        default_cwd = Path(cwd_opts[0][1])
        discovered = discover_project_tasks(self.project_root, self.repo_root)
        self._tasks = (*discovered, *self._builtin_tasks(default_cwd))
        trusted_fps = self.ide.session.trusted_task_fingerprints()
        dbt_home = self._dbt_home()

        settings = self.ide.session.dbt_target_settings(str(dbt_home)) if dbt_home else None
        env_ctx = resolve_dbt_command_context(
            dbt_home or self.project_root,
            runtime_override=self.ide.session.dbt_runtime_path,
            target_settings=settings,
        )
        self._runtime_label = env_ctx.runtime_label
        placeholder = (
            "dbt run --target stage --select +model+  (Tab autocomplete · Enter run)"
            if dbt_home is not None
            else "Command to run (e.g. git status, make test, pre-commit run)"
        )

        with Vertical(classes="dbt-dialog"):
            yield Static(
                "Command Runner · dbt CLI IntelliSense & Terminal" if dbt_home else "Terminal Command Runner · Stream in Runs or Suspend TUI",
                id="cmd-title",
                markup=False,
            )
            yield Static(env_ctx.summary_line, id="cmd-env-summary", markup=False)
            yield _CommandInput(
                value=self._initial_command,
                placeholder=placeholder,
                id="cmd-input",
                compact=True,
            )
            yield Static("", id="cmd-preview", markup=False)
            comp_list = _CliCompletionList(id="cmd-completions", markup=False)
            comp_list.border_title = "IntelliSense"
            yield comp_list
            task_list = OptionList(id="cmd-tasks", markup=False)
            task_list.border_title = "Recent commands, project tasks & presets (Enter to load)"
            for idx, hist_cmd in enumerate(self._history[:8]):
                task_list.add_option(Option(
                    Text.assemble((hist_cmd, "bold"), ("  recent", "dim")),
                    id=f"history:{idx}",
                ))
            for task in self._tasks:
                badge = "[trusted]" if (task.project_defined and task.trust_fingerprint in trusted_fps) else (
                    "[needs trust]" if task.project_defined else "[built-in]"
                )
                mode_tag = "interactive" if task.mode == "interactive" else "stream"
                label = f"{task.name}  ({mode_tag} · {badge})"
                if task.source_file:
                    label += f"  [{task.source_file}]"
                task_list.add_option(Option(label, id=task.id))
            yield task_list
            yield Static(
                "Tab accept · ↑↓ choose / history · Ctrl+Space suggest · Enter run · Esc close",
                id="cmd-hint",
                markup=False,
            )
            with Horizontal(classes="cmd-row"):
                yield Select(
                    [("Non-interactive (stream in Runs)", "non_interactive"),
                     ("Interactive (suspend TUI & hand over terminal)", "interactive")],
                    value=self._initial_mode,
                    allow_blank=False,
                    id="cmd-mode",
                    compact=True,
                )
                yield Select(cwd_opts, value=cwd_opts[0][1], allow_blank=False, id="cmd-cwd", compact=True)
            with Horizontal(id="cmd-pause-row"):
                yield Switch(value=False, id="cmd-pause-exit")
                yield Static("Pause for Enter before returning to DataPug (interactive mode)",
                             id="cmd-pause-label", markup=False)
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Run", id="cmd-run", variant="primary", compact=True)
                if trusted_fps:
                    yield Button(f"Revoke trust ({len(trusted_fps)})", id="cmd-revoke-trust", variant="warning", compact=True)
                yield Button("Close", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        self._sync_pause_row()
        self._refresh_preview()
        dbt_home = self._dbt_home()
        if dbt_home is not None:
            self.run_worker(self._load_dbt_context(dbt_home), group="cmd-dbt-context", exclusive=True, exit_on_error=False)
            dirty = self.ide._unsaved_dbt_draft_paths()
            if dirty:
                count = len(dirty)
                self._message(f"Note: {count} unsaved dbt draft{'s' if count != 1 else ''} — dbt reads saved files on disk.")

    async def _load_dbt_context(self, dbt_home: Path) -> None:
        cli_mod = _cli_mod()
        if cli_mod is None:
            return
        home_str = str(dbt_home)
        cached_index = self.ide.dbt_authoring._index
        if cached_index is not None and str(cached_index.project.root) != home_str:
            cached_index = None
        settings = self.ide.session.dbt_target_settings(home_str)
        protected = dict(self.ide.session.workspace.get("protected_dbt_outputs", {}))
        dialect = self.ide.session.source.dialect
        drafts = self.ide._dbt_project_drafts(home_str) if cached_index is None else None
        ctx = await asyncio.to_thread(
            cli_mod.collect_dbt_cli_context,
            dbt_home,
            index=cached_index,
            target_settings=settings,
            protected_outputs=protected,
            runtime_label=self._runtime_label,
            dialect=dialect,
            drafts=drafts,
        )
        if not self.is_mounted or not self.ide.session.dbt_enabled:
            return
        self._dbt_ctx = ctx
        self._refresh_preview()
        if self._completions_open or self.query_one("#cmd-input", Input).value != self._initial_command:
            self._refresh_completions(force=self._completions_open)

    def _sync_pause_row(self) -> None:
        mode = str(self.query_one("#cmd-mode", Select).value)
        self.query_one("#cmd-pause-row").display = (mode == "interactive")

    @on(Select.Changed, "#cmd-mode")
    def _mode_changed(self) -> None:
        self._sync_pause_row()
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        text = self.query_one("#cmd-input", Input).value
        mode = str(self.query_one("#cmd-mode", Select).value)
        cli_mod = _cli_mod()
        widget = self.query_one("#cmd-preview", Static)
        if cli_mod is None:
            hint = "Enter a terminal command or choose a preset below." if not text.strip() else (
                f"Interactive terminal: {text.strip()}" if mode == "interactive" else f"Stream in Runs: {text.strip()}"
            )
            widget.update(hint)
            widget.set_class(False, "preview-ok")
            widget.set_class(False, "preview-warn")
            widget.set_class(False, "preview-error")
            return
        preview = cli_mod.describe_command_preview(text, self._dbt_ctx, mode=mode)
        widget.update(preview.text)
        widget.set_class(preview.tone == "ok", "preview-ok")
        widget.set_class(preview.tone == "warn", "preview-warn")
        widget.set_class(preview.tone == "error", "preview-error")

    def _show_completions(self, visible: bool) -> None:
        self._completions_open = visible
        self.query_one("#cmd-completions").display = visible
        self.query_one("#cmd-tasks").display = not visible
        hint = self.query_one("#cmd-hint", Static)
        if visible and self._completion_navigated:
            hint.update("Tab / Enter accept · ↑↓ choose · Ctrl+Enter run · Esc close")
        elif visible:
            hint.update("Tab accept · ↑↓ choose · Enter run · Ctrl+Space refresh · Esc close")
        else:
            hint.update("Tab accept · ↑↓ history · Ctrl+Space suggest · Enter run · Esc close")

    def _format_completion(self, item: Any) -> Text:
        if item.detail:
            return Text.assemble((item.label, "bold"), "  ", (item.detail, "dim"))
        return Text(item.label, style="bold")

    def _refresh_completions(self, *, force: bool = False) -> None:
        cli_mod = _cli_mod()
        if cli_mod is None:
            self._completions = ()
            self._completion_navigated = False
            self._show_completions(False)
            return
        inp = self.query_one("#cmd-input", Input)
        text = inp.value
        if not force and not text.strip():
            self._completions = ()
            self._completion_navigated = False
            self._show_completions(False)
            return
        result = cli_mod.complete_cli(
            text,
            inp.cursor_position,
            self._dbt_ctx,
            tasks=self._tasks,
            history=self._history,
        )
        self._completions = result.items
        self._completion_navigated = False
        listing = self.query_one("#cmd-completions", _CliCompletionList)
        if not result.items:
            listing.clear_options()
            self._show_completions(False)
            return
        listing.border_title = f"IntelliSense · {result.title}"
        listing.set_options([Option(self._format_completion(item), id=str(idx)) for idx, item in enumerate(result.items)])
        listing.highlighted = 0
        self._show_completions(True)

    def _accept_completion(self, index: int | None = None) -> bool:
        if not self._completions_open or not self._completions:
            return False
        listing = self.query_one("#cmd-completions", _CliCompletionList)
        idx = listing.highlighted if index is None else index
        if idx is None or not 0 <= idx < len(self._completions):
            return False
        item = self._completions[idx]
        cli_mod = _cli_mod()
        if cli_mod is None:
            return False
        inp = self.query_one("#cmd-input", Input)
        new_text, new_cursor = cli_mod.apply_cli_completion(inp.value, item)
        self._programmatic_edit = True
        try:
            inp.value = new_text
            inp.cursor_position = new_cursor
        finally:
            self._programmatic_edit = False
        self._history_index = None
        self._selected_task = None
        self._completion_navigated = False
        self._refresh_preview()
        if item.retrigger:
            self._refresh_completions(force=True)
        else:
            self._show_completions(False)
        inp.focus()
        return True

    def _cycle_history(self, direction: int) -> bool:
        if not self._history:
            return False
        inp = self.query_one("#cmd-input", Input)
        if self._history_index is None:
            if direction < 0:
                self._history_draft = inp.value
                self._history_index = 0
            else:
                return False
        else:
            next_idx = self._history_index - direction
            if next_idx < 0:
                self._history_index = None
                self._programmatic_edit = True
                try:
                    inp.value = self._history_draft
                    inp.cursor_position = len(self._history_draft)
                finally:
                    self._programmatic_edit = False
                self._refresh_preview()
                return True
            if next_idx >= len(self._history):
                next_idx = len(self._history) - 1
            self._history_index = next_idx
        chosen = self._history[self._history_index]
        self._programmatic_edit = True
        try:
            inp.value = chosen
            inp.cursor_position = len(chosen)
        finally:
            self._programmatic_edit = False
        self._selected_task = None
        self._refresh_preview()
        return True

    def action_trigger_completion(self) -> None:
        self.query_one("#cmd-input", Input).focus()
        self._refresh_completions(force=True)

    def action_force_run(self) -> None:
        self._submit()

    def _handle_input_key(self, event: events.Key) -> bool:
        key = event.key
        if key == "tab" and self._completions_open and self._completions:
            return self._accept_completion()
        if key in {"down", "up"}:
            if self._completions_open and self._completions:
                listing = self.query_one("#cmd-completions", _CliCompletionList)
                cur = listing.highlighted or 0
                delta = 1 if key == "down" else -1
                listing.highlighted = (cur + delta) % len(self._completions)
                self._completion_navigated = True
                self._show_completions(True)
                return True
            if key == "up" and self._cycle_history(-1):
                return True
            if key == "down" and self._history_index is not None and self._cycle_history(1):
                return True
        if key == "enter" and self._completions_open and self._completion_navigated and self._completions:
            return self._accept_completion()
        if key in {"left", "right", "home", "end"} and self._completions_open:
            self.call_after_refresh(self._refresh_completions, force=True)
        return False

    @on(OptionList.OptionSelected, "#cmd-completions")
    def _completion_clicked(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._accept_completion(event.option_index)

    @on(OptionList.OptionSelected, "#cmd-tasks")
    def _select_task(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        opt_id = event.option_id or ""
        if opt_id.startswith("history:"):
            idx_str = opt_id.partition(":")[2]
            if idx_str.isdigit() and int(idx_str) < len(self._history):
                cmd = self._history[int(idx_str)]
                inp = self.query_one("#cmd-input", Input)
                self._programmatic_edit = True
                try:
                    inp.value = cmd
                    inp.cursor_position = len(cmd)
                finally:
                    self._programmatic_edit = False
                self._selected_task = None
                self._refresh_preview()
                inp.focus()
            return
        task = next((t for t in self._tasks if t.id == opt_id), None)
        if task is None:
            return
        self._selected_task = task
        inp = self.query_one("#cmd-input", Input)
        self._programmatic_edit = True
        try:
            inp.value = task.command_display
            inp.cursor_position = len(task.command_display)
        finally:
            self._programmatic_edit = False
        self.query_one("#cmd-mode", Select).value = task.mode
        cwd_select = self.query_one("#cmd-cwd", Select)
        target_cwd = str(task.cwd.resolve())
        for _, value in self._cwd_options():
            if value == target_cwd:
                cwd_select.value = target_cwd
                break
        self._sync_pause_row()
        self._refresh_preview()
        self._message(task.description)
        inp.focus()

    @on(Input.Changed, "#cmd-input")
    def _input_changed(self, event: Input.Changed) -> None:
        if self._selected_task is not None and event.value.strip() != self._selected_task.command_display.strip():
            self._selected_task = None
        self._refresh_preview()
        if not self._programmatic_edit:
            self._history_index = None
            self._refresh_completions(force=False)

    @on(Button.Pressed, "#cmd-revoke-trust")
    def _revoke(self) -> None:
        try:
            self.ide.session.revoke_trusted_tasks()
        except ValueError as exc:
            self._message(str(exc))
            return
        self.query_one("#cmd-revoke-trust", Button).display = False
        self._message("Revoked saved workspace task trust.")

    @on(Input.Submitted, "#cmd-input")
    @on(Button.Pressed, "#cmd-run")
    def _submit(self) -> None:
        raw = self.query_one("#cmd-input", Input).value
        mode_val = str(self.query_one("#cmd-mode", Select).value)
        mode: CommandMode = "interactive" if mode_val == "interactive" else "non_interactive"
        cwd = Path(str(self.query_one("#cmd-cwd", Select).value))
        pause_on_exit = bool(self.query_one("#cmd-pause-exit", Switch).value)
        try:
            argv = parse_custom_command(raw)
        except CommandRunnerError as exc:
            self._message(str(exc))
            return

        dbt_home = self._dbt_home()
        parsed_dbt: Any = None
        cli_mod = _cli_mod()
        if dbt_home is not None and cli_mod is not None:
            candidate = cli_mod.parse_dbt_cli_command(argv, dbt_enabled=True)
            if candidate.is_dbt:
                if candidate.error:
                    self._message(candidate.error)
                    return
                if self._dbt_ctx is not None and not candidate.profiles_dir:
                    eff_target = candidate.target_override or self._dbt_ctx.active_target or self._dbt_ctx.default_target
                    t_item = next((t for t in self._dbt_ctx.targets if t.name == eff_target), None)
                    if t_item is not None and t_item.is_protected:
                        self._message(
                            f"PROTECTED: dbt target '{t_item.name}' is blocked. Choose another --target."
                        )
                        return
                parsed_dbt = candidate
                if candidate.normalized_argv:
                    argv = candidate.normalized_argv

        task = self._selected_task
        if task is None:
            # Match against discovered project tasks if user typed the exact command.
            task = next(
                (t for t in self._tasks if t.project_defined and t.argv == argv and t.cwd.resolve() == cwd.resolve()),
                None,
            )
        spec = CommandSpec(
            argv=argv,
            cwd=cwd,
            mode=mode,
            label=task.name if task is not None else raw.strip()[:80],
            project_defined=bool(task and task.project_defined),
            trust_fingerprint=task.trust_fingerprint if task is not None else "",
            source_file=task.source_file if task is not None else "",
            pause_on_exit=pause_on_exit,
        )
        self.dismiss(CommandLaunch(raw_command=raw.strip(), spec=spec, parsed_dbt=parsed_dbt))
