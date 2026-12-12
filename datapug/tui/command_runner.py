"""Same-terminal command runner dialogs with explicit trust prompts for project tasks."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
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
from .dbt import DbtDialog

if TYPE_CHECKING:
    from .app import DataPugApp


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


class CommandRunnerScreen(DbtDialog):
    """Run non-interactive streamed commands or suspend the TUI for an interactive terminal session."""

    AUTO_FOCUS = "#cmd-input"
    DEFAULT_CSS = """
    CommandRunnerScreen .dbt-dialog { width: 92; height: 86%; padding: 1 2; }
    CommandRunnerScreen #cmd-env-summary { color: $text-muted; margin-bottom: 1; }
    CommandRunnerScreen #cmd-tasks { height: 1fr; min-height: 5; margin-bottom: 1; }
    CommandRunnerScreen .cmd-row { height: auto; margin-bottom: 1; }
    CommandRunnerScreen .cmd-row Select { width: 1fr; margin-right: 1; }
    CommandRunnerScreen #cmd-pause-row { height: 1; margin-bottom: 1; }
    CommandRunnerScreen #cmd-pause-label { width: auto; padding: 0 1; color: $text-muted; }
    CommandRunnerScreen #dbt-message { margin-bottom: 0; }
    """

    def __init__(self, ide: DataPugApp, *, project_root: Path | None, repo_root: Path | None,
                 initial_command: str = "", initial_mode: CommandMode = "non_interactive") -> None:
        super().__init__()
        self.ide = ide
        self.project_root = project_root
        self.repo_root = repo_root
        self._initial_command = initial_command
        self._initial_mode: CommandMode = initial_mode
        self._tasks: tuple[ProjectTask, ...] = ()
        self._selected_task: ProjectTask | None = None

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

        home = self.ide._dbt_home or (self.ide.session.dbt_project_dir if self.ide.session.dbt_enabled else "")
        settings = self.ide.session.dbt_target_settings(home) if home else None
        env_ctx = resolve_dbt_command_context(
            Path(home) if home else self.project_root,
            runtime_override=self.ide.session.dbt_runtime_path,
            target_settings=settings,
        )

        with Vertical(classes="dbt-dialog"):
            yield Static("Terminal Command Runner · Stream in Runs or Suspend TUI", markup=False)
            yield Static(env_ctx.summary_line, id="cmd-env-summary", markup=False)
            task_list = OptionList(id="cmd-tasks", markup=False)
            task_list.border_title = "Project tasks & presets (Enter to load)"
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
            yield Input(value=self._initial_command, placeholder="Command to run (e.g. make test, pre-commit run, git status)",
                        id="cmd-input", compact=True)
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

    @on(OptionList.OptionSelected, "#cmd-tasks")
    def _select_task(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        task = next((t for t in self._tasks if t.id == event.option_id), None)
        if task is None:
            return
        self._selected_task = task
        self.query_one("#cmd-input", Input).value = task.command_display
        self.query_one("#cmd-mode", Select).value = task.mode
        cwd_select = self.query_one("#cmd-cwd", Select)
        target_cwd = str(task.cwd.resolve())
        for _, value in self._cwd_options():
            if value == target_cwd:
                cwd_select.value = target_cwd
                break
        self._message(task.description)

    @on(Input.Changed, "#cmd-input")
    def _input_changed(self, event: Input.Changed) -> None:
        if self._selected_task is not None and event.value.strip() != self._selected_task.command_display.strip():
            self._selected_task = None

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
        self.dismiss(spec)
