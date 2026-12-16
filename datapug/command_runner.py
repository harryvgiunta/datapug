"""Managed same-terminal command runner with streaming, TUI suspend handoff, trust, and change detection."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from time import time
import tomllib
from typing import Any, Literal

from datapug.dbt import DbtError, _linked, _safe_root
from datapug.dbt_files import DbtFiles
from datapug.dbt_profiles import DbtTarget, DbtTargetSettings, _env_lookup
from datapug.dbt_run import (
    _WINDOWS_GATE,
    _WindowsJob,
    _dbt_in,
    _environment_of,
    _kill_and_reap,
    _stop_process_tree,
    discover_dbt_project,
    find_dbt_runtime,
)

CommandMode = Literal["non_interactive", "interactive"]
CommandStatus = Literal["success", "failed", "cancelled"]

_MAX_TASK_FILE_BYTES = 128 * 1024
_MAX_STREAM_BYTES = 1024 * 1024
_MAX_STREAM_LINES = 4_000
_MAX_FINGERPRINT_ENTRIES = 10_000
_MAX_HASH_FILES = 512
_MAX_HASH_FILE_BYTES = 64 * 1024
_MAX_HASH_TOTAL_BYTES = 8 * 1024 * 1024
_FINGERPRINT_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "target", "logs", "dbt_packages",
    "dbt_modules", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
})

_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_MAKE_TARGET = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.-]{0,63})\s*:(?![=:])")
_JUST_RECIPE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_-]{0,63})(?:\s+[^:#\r\n]*)?:(?!=)")


class CommandRunnerError(DbtError):
    """Safe, user-displayable error from the managed command runner."""

    def __init__(self, message: str, *, changes: FingerprintDiff | None = None) -> None:
        super().__init__(message)
        self.changes = changes


@dataclass(frozen=True, slots=True)
class ProjectTask:
    id: str
    name: str
    argv: tuple[str, ...]
    cwd: Path
    mode: CommandMode
    source_file: str = ""
    description: str = ""
    project_defined: bool = False
    trust_fingerprint: str = ""

    @property
    def command_display(self) -> str:
        return " ".join(shlex.quote(arg) for arg in self.argv)


@dataclass(frozen=True, slots=True)
class CommandSpec:
    argv: tuple[str, ...]
    cwd: Path
    mode: CommandMode = "non_interactive"
    label: str = ""
    project_defined: bool = False
    trust_fingerprint: str = ""
    source_file: str = ""
    pause_on_exit: bool = False
    timeout_seconds: float = 300.0
    env_overrides: Mapping[str, str] | None = None
    env_unset: tuple[str, ...] = ()

    @property
    def display_label(self) -> str:
        if self.label:
            return self.label
        return " ".join(self.argv)[:80] or "Command"


@dataclass(frozen=True, slots=True)
class WorkspaceFingerprint:
    project_root: Path | None
    repo_root: Path | None
    is_real_git: bool
    git_markers: tuple[tuple[str, int, int, bytes], ...]
    files: tuple[tuple[str, int, int, bytes], ...]


@dataclass(frozen=True, slots=True)
class FingerprintDiff:
    changed: bool
    git_changed: bool = False
    repo_kind_changed: bool = False
    changed_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CommandResult:
    exit_code: int | None
    status: CommandStatus
    lines: tuple[str, ...]
    truncated: bool
    started: float
    finished: float
    changes: FingerprintDiff
    label: str = ""
    mode: CommandMode = "non_interactive"


def sanitize_output_line(text: str) -> str:
    """Strip ANSI escape sequences and non-printable terminal control chars from streamed output."""
    cleaned = _ANSI_ESCAPE.sub("", text).rstrip("\r\n")
    return "".join(ch if (ch == "\t" or (ch.isprintable() and ord(ch) >= 32)) else " " for ch in cleaned)


def task_trust_fingerprint(cwd: Path, argv: tuple[str, ...], source_file: str, source_bytes: bytes) -> str:
    """Deterministic SHA-256 fingerprint tying task approval to the exact file bytes and argv."""
    hasher = hashlib.sha256()
    hasher.update(str(cwd.resolve()).casefold().encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(source_file.encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(hashlib.sha256(source_bytes).digest())
    hasher.update(b"\0")
    for part in argv:
        hasher.update(part.encode("utf-8"))
        hasher.update(b"\0")
    return hasher.hexdigest()


def parse_custom_command(command_text: str) -> tuple[str, ...]:
    """Split a user-entered command into explicit argv tokens without invoking a shell."""
    raw = command_text.strip()
    if not raw:
        raise CommandRunnerError("Enter a command to run.")
    if any(ord(ch) < 32 and ch not in "\t" for ch in raw):
        raise CommandRunnerError("Command contains unsupported control characters.")
    try:
        tokens = shlex.split(raw, posix=(os.name != "nt"))
    except ValueError as exc:
        raise CommandRunnerError(f"Could not parse command quoting: {exc}") from None
    if os.name == "nt":
        # shlex with posix=False retains wrapping quotes on Windows arguments.
        cleaned: list[str] = []
        for token in tokens:
            if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
                cleaned.append(token[1:-1])
            else:
                cleaned.append(token)
        tokens = cleaned
    if not tokens or not tokens[0]:
        raise CommandRunnerError("Enter a command to run.")
    return tuple(tokens)


def _read_bounded(path: Path, limit: int = _MAX_TASK_FILE_BYTES) -> bytes | None:
    try:
        if _linked(path) or not path.is_file():
            return None
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
        if len(data) > limit:
            return None
        return data
    except OSError:
        return None


def _discover_makefile(directory: Path, tasks: list[ProjectTask], seen: set[str]) -> None:
    for filename in ("Makefile", "makefile", "GNUmakefile"):
        candidate = directory / filename
        data = _read_bounded(candidate)
        if data is None:
            continue
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            continue
        found = 0
        for line in text.splitlines():
            match = _MAKE_TARGET.match(line)
            if not match:
                continue
            target = match.group(1)
            if target.startswith(".") or target in {"PHONY", "DEFAULT", "SUFFIXES"}:
                continue
            argv = ("make", target)
            key = f"{directory.resolve()}::{' '.join(argv)}"
            if key in seen:
                continue
            seen.add(key)
            fp = task_trust_fingerprint(directory, argv, filename, data)
            tasks.append(ProjectTask(
                id=f"make:{filename}:{target}",
                name=f"make {target}",
                argv=argv,
                cwd=directory,
                mode="interactive",
                source_file=filename,
                description=f"Target from {filename}",
                project_defined=True,
                trust_fingerprint=fp,
            ))
            found += 1
            if found >= 32:
                break
        break


def _discover_justfile(directory: Path, tasks: list[ProjectTask], seen: set[str]) -> None:
    for filename in ("justfile", "Justfile", ".justfile"):
        candidate = directory / filename
        data = _read_bounded(candidate)
        if data is None:
            continue
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            continue
        found = 0
        for line in text.splitlines():
            if not line or line[0].isspace() or line.startswith(("#", "[", "set ", "alias ", "export ", "import ")):
                continue
            match = _JUST_RECIPE.match(line)
            if not match:
                continue
            recipe = match.group(1)
            if recipe.startswith("_"):
                continue
            argv = ("just", recipe)
            key = f"{directory.resolve()}::{' '.join(argv)}"
            if key in seen:
                continue
            seen.add(key)
            fp = task_trust_fingerprint(directory, argv, filename, data)
            tasks.append(ProjectTask(
                id=f"just:{filename}:{recipe}",
                name=f"just {recipe}",
                argv=argv,
                cwd=directory,
                mode="interactive",
                source_file=filename,
                description=f"Recipe from {filename}",
                project_defined=True,
                trust_fingerprint=fp,
            ))
            found += 1
            if found >= 32:
                break
        break


def _discover_pre_commit(directory: Path, tasks: list[ProjectTask], seen: set[str]) -> None:
    filename = ".pre-commit-config.yaml"
    data = _read_bounded(directory / filename)
    if data is None:
        return
    for suffix, argv, desc in (
        ("staged", ("pre-commit", "run"), "Run pre-commit hooks on staged files"),
        ("all", ("pre-commit", "run", "--all-files"), "Run pre-commit hooks on all files"),
    ):
        key = f"{directory.resolve()}::{' '.join(argv)}"
        if key in seen:
            continue
        seen.add(key)
        fp = task_trust_fingerprint(directory, argv, filename, data)
        tasks.append(ProjectTask(
            id=f"pre-commit:{suffix}",
            name=" ".join(argv),
            argv=argv,
            cwd=directory,
            mode="interactive",
            source_file=filename,
            description=desc,
            project_defined=True,
            trust_fingerprint=fp,
        ))


def _discover_pyproject_tasks(directory: Path, tasks: list[ProjectTask], seen: set[str]) -> None:
    filename = "pyproject.toml"
    data = _read_bounded(directory / filename)
    if data is None:
        return
    try:
        parsed = tomllib.loads(data.decode("utf-8-sig"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        return
    tool = parsed.get("tool")
    datapug = tool.get("datapug") if isinstance(tool, dict) else None
    declared = datapug.get("tasks") if isinstance(datapug, dict) else None
    if not isinstance(declared, dict):
        return
    for name, entry in list(declared.items())[:32]:
        if not isinstance(name, str) or not name.strip():
            continue
        mode: CommandMode = "non_interactive"
        description = f"Task from {filename}"
        argv: tuple[str, ...] = ()
        if isinstance(entry, list) and entry and all(isinstance(x, str) and x for x in entry):
            argv = tuple(entry)
        elif isinstance(entry, dict):
            raw_cmd = entry.get("cmd")
            if isinstance(raw_cmd, list) and raw_cmd and all(isinstance(x, str) and x for x in raw_cmd):
                argv = tuple(raw_cmd)
            raw_mode = entry.get("mode")
            if raw_mode in {"interactive", "non_interactive"}:
                mode = raw_mode
            raw_desc = entry.get("description")
            if isinstance(raw_desc, str) and raw_desc.strip():
                description = raw_desc.strip()[:160]
        if not argv:
            continue
        key = f"{directory.resolve()}::{' '.join(argv)}"
        if key in seen:
            continue
        seen.add(key)
        fp = task_trust_fingerprint(directory, argv, filename, data)
        tasks.append(ProjectTask(
            id=f"pyproject:{name}",
            name=name.strip(),
            argv=argv,
            cwd=directory,
            mode=mode,
            source_file=filename,
            description=description,
            project_defined=True,
            trust_fingerprint=fp,
        ))


def _discover_datapug_toml_tasks(directory: Path, tasks: list[ProjectTask], seen: set[str]) -> None:
    filename = ".datapug.toml"
    data = _read_bounded(directory / filename)
    if data is None:
        return
    try:
        parsed = tomllib.loads(data.decode("utf-8-sig"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        return
    declared = parsed.get("tasks")
    if not isinstance(declared, dict):
        tool = parsed.get("tool")
        datapug = tool.get("datapug") if isinstance(tool, dict) else None
        declared = datapug.get("tasks") if isinstance(datapug, dict) else None
    if not isinstance(declared, dict):
        return
    for name, entry in list(declared.items())[:32]:
        if not isinstance(name, str) or not name.strip():
            continue
        mode: CommandMode = "non_interactive"
        description = f"Task from {filename}"
        argv: tuple[str, ...] = ()
        if isinstance(entry, list) and entry and all(isinstance(x, str) and x for x in entry):
            argv = tuple(entry)
        elif isinstance(entry, dict):
            raw_cmd = entry.get("cmd")
            if isinstance(raw_cmd, list) and raw_cmd and all(isinstance(x, str) and x for x in raw_cmd):
                argv = tuple(raw_cmd)
            raw_mode = entry.get("mode")
            if raw_mode in {"interactive", "non_interactive"}:
                mode = raw_mode
            raw_desc = entry.get("description")
            if isinstance(raw_desc, str) and raw_desc.strip():
                description = raw_desc.strip()[:160]
        if not argv:
            continue
        key = f"{directory.resolve()}::{' '.join(argv)}"
        if key in seen:
            continue
        seen.add(key)
        fp = task_trust_fingerprint(directory, argv, filename, data)
        tasks.append(ProjectTask(
            id=f"datapug_toml:{name}",
            name=name.strip(),
            argv=argv,
            cwd=directory,
            mode=mode,
            source_file=filename,
            description=description,
            project_defined=True,
            trust_fingerprint=fp,
        ))


def default_interactive_shell() -> tuple[str, ...]:
    if os.name == "nt":
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        return (pwsh,) if pwsh else ("cmd.exe",)
    shell = os.environ.get("SHELL")
    if shell and Path(shell).is_file():
        return (shell,)
    return ("/bin/sh",)


def discover_project_tasks(project_root: Path | None, repo_root: Path | None = None) -> tuple[ProjectTask, ...]:
    """Read-only discovery of project-defined tasks (always requires explicit trust before run)."""
    roots: list[Path] = []
    for candidate in (project_root, repo_root):
        if candidate is None:
            continue
        try:
            safe = _safe_root(candidate)
        except (DbtError, OSError, ValueError):
            continue
        if safe not in roots:
            roots.append(safe)
    tasks: list[ProjectTask] = []
    seen: set[str] = set()
    seen_ids: set[str] = set()
    for root_idx, root in enumerate(roots):
        before_len = len(tasks)
        _discover_datapug_toml_tasks(root, tasks, seen)
        _discover_pyproject_tasks(root, tasks, seen)
        _discover_makefile(root, tasks, seen)
        _discover_justfile(root, tasks, seen)
        _discover_pre_commit(root, tasks, seen)
        for idx in range(before_len, len(tasks)):
            task = tasks[idx]
            if task.id in seen_ids:
                unique_id = f"{task.id}@{root_idx}"
                tasks[idx] = ProjectTask(
                    id=unique_id,
                    name=task.name,
                    argv=task.argv,
                    cwd=task.cwd,
                    mode=task.mode,
                    source_file=task.source_file,
                    description=task.description,
                    project_defined=task.project_defined,
                    trust_fingerprint=task.trust_fingerprint,
                )
                seen_ids.add(unique_id)
            else:
                seen_ids.add(task.id)
    return tuple(tasks)


def refresh_command_spec_trust(spec: CommandSpec) -> CommandSpec:
    """Recompute the trust fingerprint from current source-file bytes before running or rerunning a task."""
    if not spec.project_defined:
        return spec
    if not spec.source_file:
        raise CommandRunnerError("Project-defined task has no verifiable source file.")
    candidate = spec.cwd / spec.source_file
    data = _read_bounded(candidate)
    if data is None:
        raise CommandRunnerError(f"Task definition file is missing or unreadable: {spec.source_file}")
    fresh_fp = task_trust_fingerprint(spec.cwd, tuple(spec.argv), spec.source_file, data)
    if fresh_fp == spec.trust_fingerprint:
        return spec
    return CommandSpec(
        argv=spec.argv,
        cwd=spec.cwd,
        mode=spec.mode,
        label=spec.label,
        project_defined=spec.project_defined,
        trust_fingerprint=fresh_fp,
        source_file=spec.source_file,
        pause_on_exit=spec.pause_on_exit,
        timeout_seconds=spec.timeout_seconds,
        env_overrides=spec.env_overrides,
    )


def _get_env_path(env: Mapping[str, str]) -> str:
    if os.name == "nt":
        for key, value in env.items():
            if key.upper() == "PATH":
                return value
        return os.defpath
    return env.get("PATH", os.defpath)


def _merged_env(
    overrides: Mapping[str, str] | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
    unset: tuple[str, ...] = (),
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    if unset:
        if os.name == "nt":
            drop = {k.upper() for k in unset}
            for existing in [k for k in env if k.upper() in drop]:
                env.pop(existing, None)
        else:
            for key in unset:
                env.pop(key, None)
    if overrides:
        if os.name == "nt":
            existing_by_upper = {k.upper(): k for k in env}
            for key, value in overrides.items():
                prev = existing_by_upper.get(key.upper())
                if prev is not None and prev != key:
                    env.pop(prev, None)
                env[key] = value
                existing_by_upper[key.upper()] = key
        else:
            env.update(overrides)
    return env


@dataclass(frozen=True, slots=True)
class ResolvedCommandContext:
    """Resolved dbt runtime, profiles directory, target, and merged env overrides for the command runner."""

    runtime_label: str = ""
    runtime_argv: tuple[str, ...] = ()
    runtime_env_path: str = ""
    profiles_dir: str = ""
    target_name: str = ""
    env_overrides: tuple[tuple[str, str], ...] = ()
    warning: str = ""
    runtime_error: str = ""
    project_root: Path | None = None
    target: DbtTarget | None = None
    dbt_env: tuple[tuple[str, str], ...] = ()
    dbt_env_unset: tuple[str, ...] = ()

    def overrides_dict(self) -> dict[str, str]:
        return dict(self.env_overrides)

    @property
    def summary_line(self) -> str:
        parts: list[str] = []
        if self.runtime_label:
            parts.append(f"dbt runtime: {self.runtime_label}")
        if self.target_name:
            parts.append(f"target: {self.target_name}")
        if self.profiles_dir:
            parts.append(f"profiles: {self.profiles_dir}")
        if self.warning:
            parts.append(f"({self.warning})")
        return " · ".join(parts) if parts else "Environment: inheriting current shell PATH"


def build_command_env(
    *,
    runtime_path: str = "",
    profiles_dir: str = "",
    dbt_target: str = "",
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Compute environment overrides inheriting the active dbt runtime venv, PATH, profiles, and target."""
    overrides: dict[str, str] = {}
    current_path = _get_env_path(os.environ if base_env is None else base_env)
    if runtime_path and runtime_path.strip():
        try:
            rt = Path(runtime_path).expanduser().resolve()
            bin_dir: Path | None = None
            venv_root: Path | None = None
            if rt.is_dir():
                subdir_name = "Scripts" if os.name == "nt" else "bin"
                sub = rt / subdir_name
                if sub.is_dir():
                    bin_dir = sub
                    venv_root = rt
                elif rt.name.casefold() in {"scripts", "bin"}:
                    bin_dir = rt
                    venv_root = rt.parent if rt.parent.is_dir() else None
                else:
                    bin_dir = rt
                    venv_root = _environment_of(rt)
            else:
                bin_dir = rt.parent
                if bin_dir.name.casefold() in {"scripts", "bin"} and bin_dir.parent.is_dir():
                    venv_root = bin_dir.parent
                else:
                    venv_root = _environment_of(rt)
            if bin_dir is not None and bin_dir.is_dir():
                if venv_root is not None and venv_root.is_dir():
                    overrides["VIRTUAL_ENV"] = str(venv_root)
                bins = (
                    (bin_dir, venv_root / "Library" / "bin", venv_root / "Library" / "usr" / "bin", venv_root)
                    if (os.name == "nt" and venv_root is not None)
                    else (bin_dir,)
                )
                prefix = [str(p) for p in bins if p is not None and p.is_dir()]
                if prefix:
                    overrides["PATH"] = os.pathsep.join((*prefix, current_path)) if current_path else os.pathsep.join(prefix)
        except OSError:
            pass
    if profiles_dir and profiles_dir.strip():
        try:
            p = Path(profiles_dir).expanduser().resolve()
            overrides["DBT_PROFILES_DIR"] = str(p.parent if p.is_file() else p)
        except OSError:
            overrides["DBT_PROFILES_DIR"] = profiles_dir.strip()
        overrides["DBT_ENGINE_PROFILES_DIR"] = overrides["DBT_PROFILES_DIR"]
    if dbt_target and dbt_target.strip():
        overrides["DBT_ENGINE_TARGET"] = overrides["DBT_TARGET"] = dbt_target.strip()
    return overrides


def resolve_dbt_command_context(
    project_root: Path | None,
    *,
    runtime_override: str = "",
    target_settings: DbtTargetSettings | None = None,
    base_env: Mapping[str, str] | None = None,
) -> ResolvedCommandContext:
    """Resolve the exact dbt runtime, profiles directory, target, and env used by structured dbt commands."""
    settings = target_settings or DbtTargetSettings()
    target = None
    profiles_dir = settings.profiles_path.strip()
    target_name = settings.override.strip()
    warning = ""
    runtime_label = ""
    runtime_argv: tuple[str, ...] = ()
    runtime_env_path = runtime_override.strip()
    runtime_error = ""
    runtime = None

    if project_root is not None and project_root.is_dir():
        project: DbtFiles | None = None
        try:
            project = DbtFiles(project_root)
        except (DbtError, OSError):
            project = None
        if project is not None:
            try:
                target = settings.resolve(project.root, project.config)
                if target is not None:
                    profiles_dir = str(target.profiles_dir)
                    target_name = target.name
            except (DbtError, OSError) as exc:
                warning = str(exc)
                if not profiles_dir:
                    try:
                        candidate = settings.profiles_directory(project.root)
                        if (candidate / "profiles.yml").is_file():
                            profiles_dir = str(candidate)
                    except DbtError:
                        pass
        try:
            runtime = find_dbt_runtime(project.root if project is not None else project_root, runtime_override, target=target)
            runtime_label = runtime.label
            runtime_argv = runtime.argv
            if runtime.environment is not None:
                runtime_env_path = str(runtime.environment)
            elif runtime.argv:
                exe = Path(runtime.argv[0])
                if runtime.label == "Bundled dbt Core":
                    py_dir = Path(sys.executable).parent
                    if _dbt_in(py_dir) is not None or _environment_of(Path(sys.executable)) is not None:
                        runtime_env_path = str(py_dir)
                elif exe.is_file():
                    runtime_env_path = str(exe)
        except (DbtError, OSError) as exc:
            runtime_error = str(exc)
            runtime_env_path = ""
            if not warning:
                warning = runtime_error
    elif runtime_override.strip():
        try:
            runtime = find_dbt_runtime(Path.cwd(), runtime_override)
            runtime_label = runtime.label
            runtime_argv = runtime.argv
            if runtime.environment is not None:
                runtime_env_path = str(runtime.environment)
        except (DbtError, OSError) as exc:
            runtime_error = str(exc)
            runtime_env_path = ""
            if not warning:
                warning = runtime_error

    dbt_env = {}
    dbt_env_unset: tuple[str, ...] = ()
    if runtime is not None and runtime.uv_run:
        # uv's bin directory isn't a venv. Only change uv settings for managed dbt commands.
        runtime_env_path = ""
        dbt_env = runtime.uv_env(_get_env_path(os.environ if base_env is None else base_env), project_root or Path.cwd())
        dbt_env_unset = ("VIRTUAL_ENV", "CONDA_PREFIX", "UV_ENV_FILE", "UV_PROJECT", "UV_PROJECT_ENVIRONMENT")
    overrides = build_command_env(
        runtime_path=runtime_env_path,
        profiles_dir=profiles_dir,
        dbt_target=target_name,
        base_env=base_env,
    )
    return ResolvedCommandContext(
        dbt_env=tuple(dbt_env.items()),
        dbt_env_unset=dbt_env_unset,
        runtime_label=runtime_label,
        runtime_argv=runtime_argv,
        runtime_env_path=runtime_env_path,
        profiles_dir=overrides.get("DBT_PROFILES_DIR", profiles_dir),
        target_name=target_name,
        env_overrides=tuple(overrides.items()),
        warning=warning,
        runtime_error=runtime_error,
        project_root=project_root,
        target=target,
    )


def _terminal_dbt_target(
    spec: CommandSpec,
    ctx: ResolvedCommandContext,
    overrides: Mapping[str, str],
    *,
    dbt_args: tuple[str, ...] | None = None,
) -> DbtTarget | None:
    """Resolve the output dbt will use, not just the workspace default shown in the dialog."""
    args = spec.argv[1:] if dbt_args is None else dbt_args
    if not args or args[0] in {"--version", "-v", "-V", "--help", "-h", "deps", "clean", "init"}:
        return None

    # Global flags can precede or follow the subcommand. Don't guess which occurrence
    # wins if different dbt versions could interpret a repeated routing flag differently.
    options: dict[str, str] = {}
    # A flag-shaped value (e.g. --log-path --target=dev) isn't necessarily a
    # routing flag. Require unambiguous positioning rather than approving a decoy.
    switches = {"--debug", "--quiet", "--full-refresh", "--fail-fast", "--no-use-colors", "--defer",
                "--no-partial-parse", "--store-failures", "--empty", "--no-write-json", "--favor-state"}
    possible_value = False
    positional = False
    tokens = iter(args)
    for token in tokens:
        option, equals, value = token.partition("=")
        if short := re.fullmatch(r"-[dqxf]*t(.*)", token):
            option, value = "--target", short[1]
        elif option not in {"--project-dir", "--profiles-dir", "--profile", "--target"}:
            positional |= token == "--"
            possible_value = (token.startswith("-") and not equals and token not in switches
                              and not re.fullmatch(r"-[dqxf]+", token))
            continue
        if positional or possible_value:
            raise CommandRunnerError(f"Move {option} immediately after the dbt subcommand to verify the destination.")
        possible_value = False
        if not value and not equals:
            value = next(tokens, "")
        if option in options or not value or value.startswith("-"):
            raise CommandRunnerError(f"Specify {option} once with a literal value to verify the dbt destination.")
        options[option] = value

    def route(option: str, variable: str) -> str:
        if option in options:
            return options[option]
        value, present = _env_lookup(overrides, variable)
        return (value or "") if present else os.environ.get(variable, "")

    project_dir = route("--project-dir", "DBT_PROJECT_DIR")
    profiles_dir = route("--profiles-dir", "DBT_PROFILES_DIR")
    profile = route("--profile", "DBT_PROFILE")
    name = route("--target", "DBT_TARGET")
    if (ctx.target is not None and ctx.project_root == spec.cwd and not project_dir and not profile
            and profiles_dir == str(ctx.target.profiles_dir) and name == ctx.target.name):
        return ctx.target

    # Relative CLI paths and the fallback profiles.yml search are based on the
    # command's cwd, which can be the enclosing repository rather than Project Home.
    try:
        if profile:
            config = {"profile": profile}
        else:
            root = spec.cwd / project_dir if project_dir else discover_dbt_project(spec.cwd)
            config = DbtFiles(root).config
        if not profiles_dir:
            profiles_dir = str(spec.cwd if (spec.cwd / "profiles.yml").exists() else Path.home() / ".dbt")
        settings = DbtTargetSettings(str(spec.cwd / profiles_dir), name)
        profile_obj = settings.profile(spec.cwd, config)
        if profile_obj is None:
            return None
        # `name` already resolved CLI flags, overrides and inherited env.
        # When cleared to empty, evaluate profiles.yml's default, never os.environ.
        effective = name or profile_obj.default
        if not effective:
            raise DbtError("Cannot resolve the default target in profiles.yml. Choose a dbt target explicitly.")
        target = profile_obj.select(effective)
    except (OSError, RuntimeError, ValueError):
        raise CommandRunnerError("Cannot verify the terminal dbt destination. Check the project, profile and target.") from None
    return target


def apply_dbt_runtime_to_spec(
    spec: CommandSpec, ctx: ResolvedCommandContext, *, guard: Callable[[DbtTarget | None], None] | None = None,
) -> CommandSpec:
    """Apply the runtime and check managed bare dbt commands before either terminal handoff."""
    merged_overrides = ctx.overrides_dict()
    if spec.env_overrides:
        # Match the child's case-insensitive environment on Windows, including
        # when a task overrides DBT_TARGET with a differently cased key.
        if os.name == "nt":
            merged_overrides = _merged_env(spec.env_overrides, base_env=merged_overrides)
        else:
            merged_overrides.update(spec.env_overrides)
    merged_unset = spec.env_unset
    argv = tuple(spec.argv)
    if argv:
        exe = argv[0]
        is_bare_dbt = (
            os.sep not in exe
            and (not os.altsep or os.altsep not in exe)
            and exe.casefold() in {"dbt", "dbt.exe"}
        )
        is_uv_dbt = (
            len(argv) >= 3
            and os.sep not in exe
            and (not os.altsep or os.altsep not in exe)
            and exe.casefold() in {"uv", "uv.exe"}
            and argv[1].casefold() == "run"
            and argv[2].casefold() in {"dbt", "dbt.exe"}
        )
        if is_bare_dbt or is_uv_dbt:
            if is_bare_dbt and ctx.runtime_error:
                raise CommandRunnerError(ctx.runtime_error)
            if is_bare_dbt and ctx.dbt_env:
                merged_overrides.update(ctx.dbt_env)
                merged_overrides["UV_WORKING_DIR"] = str(spec.cwd)
            if is_bare_dbt and ctx.dbt_env_unset:
                merged_unset = tuple(dict.fromkeys((*merged_unset, *ctx.dbt_env_unset)))
            # A task may override only one spelling. Guard and launch the same
            # destination for both older Core and DBT_ENGINE_* aware versions.
            for name in ("TARGET", "PROFILES_DIR", "PROFILE", "PROJECT_DIR"):
                engine, legacy = "DBT_ENGINE_" + name, "DBT_" + name
                for env in (spec.env_overrides or {}, merged_overrides, os.environ):
                    eng_val, eng_present = _env_lookup(env, engine)
                    leg_val, leg_present = _env_lookup(env, legacy)
                    value = eng_val or leg_val
                    if value or eng_present or leg_present:
                        pair = {engine: value or "", legacy: value or ""}
                        if os.name == "nt":
                            merged_overrides = _merged_env(pair, base_env=merged_overrides)
                        else:
                            merged_overrides.update(pair)
                        break
            if guard is not None:
                merged_overrides["PYTHON_DOTENV_DISABLED"] = "1"
                if is_uv_dbt:
                    merged_overrides["UV_NO_ENV_FILE"] = "1"
                target = _terminal_dbt_target(spec, ctx, merged_overrides, dbt_args=argv[3:] if is_uv_dbt else None)
                try:
                    guard(target)
                except DbtError as exc:
                    raise CommandRunnerError(str(exc)) from None
            if is_bare_dbt and ctx.runtime_argv:
                argv = (*ctx.runtime_argv, *argv[1:])
    if argv == tuple(spec.argv) and merged_overrides == dict(spec.env_overrides or {}) and merged_unset == spec.env_unset:
        return spec
    return CommandSpec(
        argv=argv,
        cwd=spec.cwd,
        mode=spec.mode,
        label=spec.label,
        project_defined=spec.project_defined,
        trust_fingerprint=spec.trust_fingerprint,
        source_file=spec.source_file,
        pause_on_exit=spec.pause_on_exit,
        timeout_seconds=spec.timeout_seconds,
        env_overrides=merged_overrides or None,
        env_unset=merged_unset,
    )


@contextmanager
def duckdb_handoff_guard(source_or_holder: Any):
    """Temporarily release any held DuckDB connection handle across an external command handoff.

    Prevents single-writer DuckDB file lock conflicts when an external dbt run or shell
    command accesses a local ``.duckdb`` file, and cleanly reopens the handle afterward.
    """
    if source_or_holder is None:
        yield
        return
    released = False
    reopen_fn: Callable[[], object] | None = None
    conn = getattr(source_or_holder, "connection", None)
    if conn is not None and type(conn).__module__.lstrip("_").startswith("duckdb"):
        close_fn = getattr(source_or_holder, "close", None)
        reconnect_fn = getattr(source_or_holder, "reconnect", None)
        if callable(close_fn):
            try:
                close_fn()
                released = True
                if callable(reconnect_fn):
                    reopen_fn = reconnect_fn
            except Exception:
                pass
    try:
        yield
    finally:
        if released and reopen_fn is not None:
            try:
                reopen_fn()
            except Exception:
                pass


def _find_git_dir(start: Path) -> tuple[Path, Path] | None:
    """Locate the enclosing .git directory or gitdir file without spawning subprocesses."""
    for candidate in (start, *start.parents):
        marker = candidate / ".git"
        if not os.path.lexists(marker) or _linked(marker):
            continue
        if marker.is_dir():
            return candidate, marker
        if marker.is_file():
            try:
                text = marker.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return candidate, marker
            if text.startswith("gitdir:"):
                raw = text.partition(":")[2].strip()
                resolved = (candidate / raw).resolve()
                return candidate, resolved
            return candidate, marker
    return None


def capture_workspace_fingerprint(project_root: Path | None, repo_root: Path | None = None) -> WorkspaceFingerprint:
    """Fast, bounded snapshot of Git refs/index and project files for post-command reconciliation."""
    proj = project_root.resolve() if project_root and project_root.is_dir() else None
    repo = repo_root.resolve() if repo_root and repo_root.is_dir() else None
    probe = proj or repo
    git_info = _find_git_dir(probe) if probe is not None else None
    is_real_git = git_info is not None
    actual_repo = git_info[0] if git_info is not None else repo

    git_markers: list[tuple[str, int, int, bytes]] = []
    if git_info is not None:
        _, git_dir = git_info
        for rel in ("HEAD", "index", "FETCH_HEAD", "packed-refs", "MERGE_HEAD", "REBASE_HEAD"):
            target = git_dir / rel
            try:
                st = target.lstat()
                digest = b""
                if rel != "index" and st.st_size <= _MAX_HASH_FILE_BYTES:
                    digest = hashlib.sha256(target.read_bytes()).digest()
                git_markers.append((rel, st.st_mtime_ns, st.st_size, digest))
            except OSError:
                continue
        heads_dir = git_dir / "refs" / "heads"
        if heads_dir.is_dir():
            try:
                for root_dir, _, filenames in os.walk(heads_dir):
                    for fname in sorted(filenames)[:64]:
                        target = Path(root_dir) / fname
                        try:
                            st = target.lstat()
                            digest = hashlib.sha256(target.read_bytes()).digest() if st.st_size <= 256 else b""
                            rel_ref = target.relative_to(git_dir).as_posix()
                            git_markers.append((rel_ref, st.st_mtime_ns, st.st_size, digest))
                        except OSError:
                            continue
            except OSError:
                pass

    files: list[tuple[str, int, int, bytes]] = []
    # When the dbt project sits inside an enclosing Git repo, walk from the repo
    # top-level so out-of-subfolder changes (.github/workflows, pyproject.toml,
    # sibling projects in a monorepo) are captured too.
    if actual_repo is not None and proj is not None and proj.is_relative_to(actual_repo):
        walk_root = actual_repo
    else:
        walk_root = proj or actual_repo
    if walk_root is not None and walk_root.is_dir():
        visited = 0
        hashed_files = 0
        hashed_bytes = 0
        try:
            for directory, folders, names in walk_root.walk(follow_symlinks=False):
                folders[:] = sorted(
                    d for d in folders
                    if d.casefold() not in _FINGERPRINT_SKIP_DIRS
                    and (not d.startswith(".") or d == ".github")
                    and not _linked(directory / d)
                )
                for name in sorted(names):
                    visited += 1
                    if visited > _MAX_FINGERPRINT_ENTRIES:
                        break
                    full = directory / name
                    if _linked(full):
                        continue
                    try:
                        st = full.lstat()
                    except OSError:
                        continue
                    rel = full.relative_to(walk_root).as_posix()
                    digest = b""
                    if (hashed_files < _MAX_HASH_FILES and st.st_size <= _MAX_HASH_FILE_BYTES
                            and hashed_bytes + st.st_size <= _MAX_HASH_TOTAL_BYTES):
                        try:
                            data = full.read_bytes()
                            digest = hashlib.sha256(data).digest()
                            hashed_files += 1
                            hashed_bytes += len(data)
                        except OSError:
                            pass
                    files.append((rel, st.st_mtime_ns, st.st_size, digest))
                if visited > _MAX_FINGERPRINT_ENTRIES:
                    break
        except OSError:
            pass

    return WorkspaceFingerprint(
        project_root=proj,
        repo_root=actual_repo,
        is_real_git=is_real_git,
        git_markers=tuple(sorted(git_markers)),
        files=tuple(sorted(files)),
    )


def diff_fingerprints(before: WorkspaceFingerprint, after: WorkspaceFingerprint) -> FingerprintDiff:
    """Compare before/after workspace fingerprints to decide what must be reconciled."""
    repo_kind_changed = (before.is_real_git != after.is_real_git) or (before.repo_root != after.repo_root)
    git_changed = repo_kind_changed or (before.git_markers != after.git_markers)
    before_map = {path: (mtime, size, digest) for path, mtime, size, digest in before.files}
    after_map = {path: (mtime, size, digest) for path, mtime, size, digest in after.files}
    changed_paths = sorted(
        path for path in (before_map.keys() | after_map.keys())
        if before_map.get(path) != after_map.get(path)
    )
    return FingerprintDiff(
        changed=bool(git_changed or changed_paths),
        git_changed=git_changed,
        repo_kind_changed=repo_kind_changed,
        changed_paths=tuple(changed_paths),
    )


def _resolve_argv(
    argv: tuple[str, ...],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[str, ...]:
    exe = argv[0]
    candidate = Path(exe)
    if candidate.is_absolute() or os.sep in exe or (os.altsep and os.altsep in exe):
        resolved_path = candidate if candidate.is_absolute() or cwd is None else (cwd / candidate)
        if not resolved_path.exists():
            raise CommandRunnerError(f"Executable not found: {exe}")
        return (str(resolved_path), *argv[1:])
    search_path = _get_env_path(env) if env is not None else None
    found = shutil.which(exe, path=search_path)
    if found is None:
        raise CommandRunnerError(f"Executable not found on PATH: {exe}")
    return (found, *argv[1:])


def _check_trust(spec: CommandSpec, trusted: bool) -> None:
    if spec.project_defined and not trusted:
        raise CommandRunnerError("Project-defined tasks require explicit trust before running.")
    if not spec.argv or not spec.argv[0]:
        raise CommandRunnerError("No command executable was specified.")
    if not spec.cwd.is_dir():
        raise CommandRunnerError(f"Command working directory does not exist: {spec.cwd}")


async def run_command_streaming(
    spec: CommandSpec,
    *,
    on_output: Callable[[str], None] | None = None,
    on_changes: Callable[[FingerprintDiff], None] | None = None,
    project_root: Path | None = None,
    repo_root: Path | None = None,
    trusted: bool = False,
) -> CommandResult:
    """Run a non-interactive command, streaming sanitized output with full process-tree cancellation."""
    _check_trust(spec, trusted)
    env = _merged_env(spec.env_overrides, unset=spec.env_unset)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("NO_COLOR", "1")
    argv = _resolve_argv(tuple(spec.argv), env=env, cwd=spec.cwd)
    before = await asyncio.to_thread(capture_workspace_fingerprint, project_root or spec.cwd, repo_root)
    started = time()

    async def _capture_changes() -> FingerprintDiff:
        snap = asyncio.create_task(
            asyncio.to_thread(capture_workspace_fingerprint, project_root or spec.cwd, repo_root)
        )
        after: WorkspaceFingerprint | None = None
        while not snap.done():
            try:
                after = await asyncio.shield(snap)
            except asyncio.CancelledError:
                continue
        if after is None:
            after = snap.result()
        diff = diff_fingerprints(before, after)
        if on_changes is not None:
            on_changes(diff)
        return diff

    job = _WindowsJob() if os.name == "nt" else None
    spawn_argv = (
        (getattr(sys, "_base_executable", sys.executable), "-I", "-S", "-c", _WINDOWS_GATE, *argv)
        if job is not None
        else argv
    )

    lines: list[str] = []
    total_bytes = 0
    truncated = False
    status: CommandStatus = "failed"
    exit_code: int | None = None

    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *spawn_argv,
        cwd=spec.cwd,
        env=env,
        stdin=subprocess.PIPE if job is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=job is None,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ))
    try:
        async with asyncio.timeout(spec.timeout_seconds):
            process = await asyncio.shield(spawn)
            if job is not None:
                job.assign(process.pid)
                assert process.stdin is not None
                process.stdin.write(b"x")
                process.stdin.close()
            assert process.stdout is not None
            while raw_line := await process.stdout.readline():
                total_bytes += len(raw_line)
                if total_bytes > _MAX_STREAM_BYTES or len(lines) >= _MAX_STREAM_LINES:
                    if not truncated:
                        truncated = True
                        notice = "Output display limit reached; remaining output is omitted."
                        lines.append(notice)
                        if on_output is not None:
                            on_output(notice)
                    continue
                clean = sanitize_output_line(raw_line.decode("utf-8", errors="replace"))
                lines.append(clean)
                if on_output is not None:
                    on_output(clean)
            exit_code = await process.wait()
            _stop_process_tree(process, job)
            status = "success" if exit_code == 0 else "failed"
    except asyncio.CancelledError:
        cleanup = asyncio.create_task(_kill_and_reap(spawn, job))
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        await _capture_changes()
        status = "cancelled"
        raise
    except TimeoutError:
        cleanup = asyncio.create_task(_kill_and_reap(spawn, job))
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        diff = await _capture_changes()
        raise CommandRunnerError(
            f"Command timed out after {int(spec.timeout_seconds)}s and was stopped.",
            changes=diff,
        ) from None
    except FileNotFoundError:
        cleanup = asyncio.create_task(_kill_and_reap(spawn, job))
        await asyncio.shield(cleanup)
        raise CommandRunnerError(f"Executable not found on PATH: {spec.argv[0]}") from None
    except OSError as exc:
        cleanup = asyncio.create_task(_kill_and_reap(spawn, job))
        await asyncio.shield(cleanup)
        raise CommandRunnerError(f"Could not launch {spec.argv[0]}: {exc.strerror or exc}") from None
    finally:
        if job is not None:
            job.close()

    changes = await _capture_changes()
    return CommandResult(
        exit_code=exit_code,
        status=status,
        lines=tuple(lines),
        truncated=truncated,
        started=started,
        finished=max(started, time()),
        changes=changes,
        label=spec.display_label,
        mode="non_interactive",
    )


def run_command_interactive(
    spec: CommandSpec,
    suspend: Callable[[], AbstractContextManager[object]],
    *,
    project_root: Path | None = None,
    repo_root: Path | None = None,
    trusted: bool = False,
    runner: Callable[[CommandSpec], int] | None = None,
) -> CommandResult:
    """Suspend the TUI, hand over the active terminal session, and cleanly resume."""
    _check_trust(spec, trusted)
    before = capture_workspace_fingerprint(project_root or spec.cwd, repo_root)
    started = time()
    exit_code: int | None = None
    lines: list[str] = []
    status: CommandStatus = "failed"

    with suspend():
        try:
            if runner is not None:
                exit_code = int(runner(spec))
            else:
                env = _merged_env(spec.env_overrides, unset=spec.env_unset)
                resolved = _resolve_argv(tuple(spec.argv), env=env, cwd=spec.cwd)
                print(f"\n[DataPug] Running interactive command in {spec.cwd}: {spec.display_label}", flush=True)
                completed = subprocess.run(list(resolved), cwd=spec.cwd, env=env)
                exit_code = int(completed.returncode)
                if spec.pause_on_exit:
                    try:
                        input(f"\n[DataPug] Exited with status {exit_code}. Press Enter to return to DataPug...")
                    except (EOFError, KeyboardInterrupt):
                        pass
            status = "success" if exit_code == 0 else "failed"
            lines.append(f"Interactive command finished with exit code {exit_code}.")
        except KeyboardInterrupt:
            exit_code = 130
            status = "cancelled"
            lines.append("Interactive command interrupted (SIGINT).")
        except FileNotFoundError:
            raise CommandRunnerError(f"Executable not found on PATH: {spec.argv[0]}") from None
        except OSError as exc:
            raise CommandRunnerError(f"Could not launch {spec.argv[0]}: {exc.strerror or exc}") from None

    after = capture_workspace_fingerprint(project_root or spec.cwd, repo_root)
    changes = diff_fingerprints(before, after)
    if changes.changed:
        lines.append(
            f"Detected workspace changes ({len(changes.changed_paths)} file(s)"
            + (", Git state updated" if changes.git_changed else "")
            + "). Reconciling workspace."
        )
    return CommandResult(
        exit_code=exit_code,
        status=status,
        lines=tuple(lines),
        truncated=False,
        started=started,
        finished=max(started, time()),
        changes=changes,
        label=spec.display_label,
        mode="interactive",
    )
