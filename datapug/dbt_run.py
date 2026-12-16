"""Plan explicit dbt commands and consume only their own structured results."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from functools import cache
from itertools import chain
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import Any, Literal, overload

import yaml

from datapug.dbt import (DbtError, DbtProject, _ARTIFACT_SCHEMA, _MAX_ARTIFACT, _artifact_directory, _linked,
                     _literal, _read_artifact, _safe_root, _yaml)
from datapug.dbt_files import DbtFile, DbtFiles
from datapug.dbt_ignore import DbtIgnore
from datapug.dbt_index import DbtIndex
from datapug.dbt_investigation import FailureEvidence, failure_evidence
from datapug.dbt_preferences import POST_AI_HOOKS
from datapug.dbt_preview import _literal_sql, dbt_preview_query, query_preview_inline
from datapug.dbt_profiles import DbtTarget, DbtTargetSettings, PostgresRoute, postgres_route
from datapug.dbt_vars import validate_run_vars
from datapug.pagila_sqlite import SQLITE_UV_ARGS, SQLITE_UV_RUNTIME

DbtRunScope = Literal["run", "run-with-deps", "run-with-descendants", "run-with-both"]
IndirectSelection = Literal["eager", "cautious", "buildable", "empty"]
INDIRECT_SELECTION_MODES: tuple[IndirectSelection, ...] = ("eager", "cautious", "buildable", "empty")
DbtModelCommand = Literal[
    DbtRunScope, "build", "test", "build-test", "test-file", "compile", "compile-project",
    "debug", "show", "show-test", "show-query", "deps", "parse",
    "seed", "snapshot", "source-freshness", "run-operation",
]
MODEL_RUN_SCOPES: dict[DbtRunScope, str] = {
    "run": "This model only",
    "run-with-deps": "Model + predecessors (ancestors)",
    "run-with-descendants": "Model + successors (descendants)",
    "run-with-both": "Model + ancestors and descendants",
}
_CLI_ARGS = ("-I", "-c", "from dbt.cli.main import cli; cli(windows_expand_args=False)")
_UV_DBT = ("uv", "run", "dbt")
UV_RUN_DBT_RUNTIME = " ".join(_UV_DBT)
_UV_RUNTIME = UV_RUN_DBT_RUNTIME
_UV_UNSET_ENV = ("VIRTUAL_ENV", "CONDA_PREFIX", "UV_ENV_FILE", "UV_PROJECT", "UV_PROJECT_ENVIRONMENT")
_SELECTOR_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,255}")
_MACRO_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}(?:\.[A-Za-z_][A-Za-z0-9_]{0,127})?")
_NODE_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,511}")
_INVOCATION_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.IGNORECASE)
_ARTIFACTS = ("manifest.json", "run_results.json")
_EVENT_LIMIT = 1024 * 1024
_PREVIEW_MAX = 100
_CELL_MAX = 4096
_LIST_PREVIEW_LIMIT = 500
# Match the project inventory ceiling. With 512-byte ASCII IDs this bounds
# each complete scope listing to under 10 MiB of ID text.
_LIST_LIMIT = 20_000
_LIVE_NODE_LIMIT = 2_000
_SELECTION_TOKEN = re.compile(r"[A-Za-z0-9_*?@+.:/\[\],][A-Za-z0-9_*?@+.:/\[\],=-]{0,511}")
_LIST_TYPES = {
    "run": {"model"},
    "test": {"test", "unit_test"},
    "build": {"model", "snapshot", "seed", "test", "unit_test", "saved_query", "exposure", "function"},
    "seed": {"seed"},
    "snapshot": {"snapshot"},
    "source-freshness": {"source"},
}


@dataclass(frozen=True)
class DbtRuntime:
    label: str
    argv: tuple[str, ...]
    environment: Path | None = None
    uv_run: bool = False

    def uv_env(self, path: str, cwd: Path) -> dict[str, str]:
        # A uv tool installation keeps its bundled dbt off PATH. Make it available
        # last, after uv's project environment and the user's own executables.
        bundled = Path(sys.executable).parent / ("dbt.exe" if os.name == "nt" else "dbt")
        if _native_dbt(bundled):
            path = os.pathsep.join((path, str(bundled.parent))) if path else str(bundled.parent)
        # Neither a dotenv file nor UV_WORKING_DIR may retarget a reviewed command.
        return {"PATH": path, "UV_NO_ENV_FILE": "1", "UV_WORKING_DIR": str(cwd)}


def discover_dbt_project(path: str | Path) -> Path:
    """Find the nearest dbt project without resolving away a refused link."""
    directory = _safe_root(path)
    for candidate in (directory, *directory.parents):
        config = candidate / "dbt_project.yml"
        if _linked(config):
            raise DbtError("dbt_project.yml cannot be a symlink or junction.")
        if config.is_file():
            return candidate
    raise DbtError("Open a directory at or below a local dbt_project.yml.")


def _native_dbt(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        if os.name != "nt":
            return os.access(path, os.X_OK)
        if path.suffix.lower() != ".exe":
            return False  # In particular do not let CreateProcess run a batch shim.
        with path.open("rb") as handle:
            header = handle.read(64)
            if len(header) != 64 or header[:2] != b"MZ":
                return False
            handle.seek(int.from_bytes(header[60:64], "little"))
            pe = handle.read(24)
        return (len(pe) == 24 and pe[:4] == b"PE\0\0" and
                int.from_bytes(pe[22:24], "little") & 0x2002 == 0x0002)
    except OSError:
        return False


def _dbt_in(directory: Path) -> Path | None:
    candidates = ((directory / "Scripts" / "dbt.exe", directory / "dbt.exe") if os.name == "nt"
                  else (directory / "bin" / "dbt", directory / "dbt"))
    return next((candidate for candidate in candidates if _native_dbt(candidate)), None)


def _absolute(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    # A drive-relative Windows path is neither a project-relative nor absolute path.
    if path.anchor and not path.is_absolute():
        raise ValueError
    return Path(os.path.abspath(root / path))


def _environment_of(executable: Path) -> Path | None:
    parent = executable.parent
    for candidate in (parent, parent.parent):
        if (candidate / "pyvenv.cfg").is_file() or (candidate / "conda-meta").is_dir():
            return candidate
    return None


def _uv_on_path() -> Path | None:
    # Never search the working directory or accept a launcher supplied by project config.
    filename = "uv.exe" if os.name == "nt" else "uv"
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"') if os.name == "nt" else entry)
        if directory.is_absolute() and _native_dbt(executable := directory / filename):
            return executable
    return None


def _project_runtime(root: Path) -> str:
    path = root / ".datapug.toml"
    if not path.is_file():
        return ""
    if _linked(path):
        raise DbtError(".datapug.toml cannot be a symlink or junction.")
    try:
        config = tomllib.loads(DbtFiles._read_file(path, path.name).text).get("dbt", {})
    except (tomllib.TOMLDecodeError, RecursionError):
        raise DbtError("Cannot read the dbt runtime. Fix the TOML in .datapug.toml.") from None
    # Project tasks require trust. A runtime declaration must never become arbitrary argv.
    if not isinstance(config, dict) or "runtime" not in config:
        return ""
    if config["runtime"] != list(_UV_DBT):
        raise DbtError('In .datapug.toml use [dbt] runtime = ["uv", "run", "dbt"] or choose a local override in Project Home.')
    return _UV_RUNTIME


def find_dbt_runtime(root: Path, override: str = "", *, target: DbtTarget | None = None) -> DbtRuntime:
    """Resolve a dbt command with filesystem lookups only (no version or activation probes)."""
    explicit = override.strip()
    effective = explicit or _project_runtime(root)
    if effective == SQLITE_UV_RUNTIME or not effective and target is not None and target.adapter == "sqlite":
        if executable := _uv_on_path():
            # Click otherwise expands selectors like '*' into project filenames on Windows,
            # and substitutes environment variables even inside the reviewed inline SQL.
            args = ((*SQLITE_UV_ARGS[:-1], "python", *_CLI_ARGS) if os.name == "nt" else SQLITE_UV_ARGS)
            return DbtRuntime("SQLite · isolated dbt-sqlite via uv", (str(executable), *args))
        raise DbtError("Install uv on PATH for this SQLite target, or select an environment with dbt-sqlite "
                       "in Workspace Settings → dbt Runtime Override.")
    if effective == _UV_RUNTIME:
        if executable := _uv_on_path():
            return DbtRuntime(_UV_RUNTIME, (str(executable), *_UV_DBT[1:]), uv_run=True)
        raise DbtError("'uv run dbt' requires uv on PATH. Install uv or turn off 'Use uv run dbt' in Project Home.")
    if effective:
        try:
            path = _absolute(root, effective)
            is_dir = path.is_dir()
            executable = _dbt_in(path) if is_dir else (path if _native_dbt(path) else _dbt_in(path))
            if executable:
                environment = path if (is_dir or executable != path) else _environment_of(executable)
                return DbtRuntime(str(executable), (str(executable),), environment)
        except (OSError, RuntimeError, ValueError):
            pass
        raise DbtError("Invalid dbt runtime override. Enter 'uv run dbt', an environment containing dbt or a dbt executable"
                       + (" (.exe on Windows)." if os.name == "nt" else "."))

    directories = [root / ".venv", root / "venv"]
    for key in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        if value := os.environ.get(key):
            try:
                directories.append(_absolute(root, value))
            except (OSError, RuntimeError, ValueError):
                continue
    for directory in directories:
        if executable := _dbt_in(directory.absolute()):
            return DbtRuntime(str(executable), (str(executable),), directory.absolute())
    filename = "dbt.exe" if os.name == "nt" else "dbt"
    for entry in os.get_exec_path():
        if not entry:
            continue  # Do not implicitly search the current directory.
        try:
            executable = _absolute(root, entry.strip('"') if os.name == "nt" else entry) / filename
            if _native_dbt(executable):
                return DbtRuntime(str(executable), (str(executable),), _environment_of(executable))
        except (OSError, RuntimeError, ValueError):
            continue
    return DbtRuntime("Bundled dbt Core", (sys.executable, *_CLI_ARGS))


def dbt_named_selectors(project: DbtFiles) -> tuple[str, ...]:
    try:
        document = project.read("selectors.yml", missing=True)
        if not document.revision:
            return ()
        data = _yaml(document.text, project.root / "selectors.yml")
        entries = data.get("selectors") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError
        names: dict[str, None] = {}
        for entry in entries:
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not _SELECTOR_NAME.fullmatch(name) or name in names:
                raise ValueError
            names[name] = None
        return tuple(names)
    except (ValueError, yaml.YAMLError, RecursionError):
        raise DbtError("Cannot read named selectors. Check selectors.yml for a selectors list with unique literal names.") from None


@dataclass(frozen=True)
class DbtNodeUpdate:
    unique_id: str
    status: str
    rows_affected: int | None = None
    execution_time: float | None = None


@dataclass(frozen=True)
class DbtNodeResult:
    unique_id: str
    status: str
    reason: str
    path: str = ""
    row: int | None = None
    evidence: FailureEvidence | None = field(default=None, repr=False)
    test_revision: str = ""
    source_revision: str = ""
    rows_affected: int | None = None
    execution_time: float | None = None
    error_detail: str = field(default="", repr=False)
    compiled_sql: str = field(default="", repr=False)


@dataclass(frozen=True)
class DbtRunResult:
    exit_code: int
    nodes: tuple[DbtNodeResult, ...] = ()
    compiled_sql: str = ""
    preview: tuple[dict[str, Any], ...] = ()
    message: str = ""
    artifact_revision: tuple = ()
    preview_available: bool = False
    invocation_id: str = ""
    invocation_route: PostgresRoute | None = field(default=None, repr=False)
    manifest_revision: tuple = ()  # Parse evidence is not compile/run/test evidence.
    listed_ids: tuple[str, ...] = ()  # Verified list output is not execution evidence.
    error_detail: str = field(default="", repr=False)


@dataclass(frozen=True)
class DbtRun:
    root: Path
    verb: str
    selector: str
    target: DbtTarget | None
    artifact_dir: Path
    log_dir: Path
    runtime: DbtRuntime
    model_path: str = ""
    source_revision: str = ""
    named_selector: str = ""
    state_path: Path | None = None
    defer: bool = False
    preview_sql: str = field(default="", repr=False)
    limit: int = 50
    profiles_dir: Path | None = None  # Fallback for debug without a resolved target.
    vars_override: str = field(default="", repr=False)
    model_scope: DbtRunScope = "run"
    package: str = ""
    version_id: str = ""
    exclude: tuple[str, ...] = ()
    project_revision: str = field(default="", repr=False)
    state_inputs: tuple = field(default=(), repr=False)
    singular_test: bool = False
    _preview_inline: str = field(default="", repr=False)
    model_inputs: tuple[tuple[str, str], ...] = ()
    selected_ids: tuple[str, ...] = ()
    project_inputs: tuple = field(default=(), repr=False)
    dispatch_guard: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    compile_report: bool = False
    full_refresh: bool = False
    threads: int | None = None
    fail_fast: bool = False
    store_failures: bool = False
    indirect_selection: IndirectSelection | None = None
    macro_name: str = ""
    macro_args: str = field(default="", repr=False)
    selector_revision: str | None = field(default=None, repr=False)
    password_provider: Callable[[DbtRun], str] | None = field(default=None, repr=False, compare=False)

    def with_review_inputs(self) -> DbtRun:
        """Bind a selection to the saved project, including additions and selector definitions."""
        project = DbtFiles(self.root)
        # A selector can change meaning without changing its name, size or timestamps.
        # Bind even the absence of selectors.yml: adding a default can change dbt ls.
        return replace(self, project_inputs=dbt_project_inputs(project),
                       selector_revision=project.read("selectors.yml", missing=True).revision)

    @property
    def _needs_graph(self) -> bool:
        return self.model_scope != "run" or self.singular_test and self.verb == "build"

    @property
    def project_compile(self) -> bool:
        return self.verb == "compile" and not self.model_path and not self.selector

    @property
    def args(self) -> tuple[str, ...]:
        return self._args(self.artifact_dir, self.log_dir)

    def _args(self, artifact_dir: Path, log_dir: Path, *, list_nodes: bool = False) -> tuple[str, ...]:
        # Older Core releases only accept these global options before the command.
        args = ["--log-path", str(log_dir), "--log-format", "json", "--log-level", "info", "--no-use-colors",
                "--no-send-anonymous-usage-stats"]
        verb = "list" if list_nodes else self.verb
        if verb not in {"debug", "deps"}:
            args.append("--no-write-json" if verb in {"show", "list"} else "--write-json")
        if verb in {"show", "compile", "parse", "list"}:
            args.append("--no-partial-parse")
        if verb == "source-freshness":
            args.extend(("source", "freshness"))
        elif verb == "run-operation":
            args.extend(("run-operation", self.macro_name))
        else:
            args.append(verb)
        args.extend(("--project-dir", str(self.root)))
        if self.target:
            args.extend(("--profiles-dir", str(self.target.profiles_dir), "--profile", self.target.profile,
                         "--target", self.target.name))
        elif self.profiles_dir:
            args.extend(("--profiles-dir", str(self.profiles_dir)))
        if self.vars_override:
            args.extend(("--vars", self.vars_override))
        if verb in {"debug", "deps"}:
            return tuple(args)
        args.extend(("--target-path", str(artifact_dir)))
        if self.verb == "parse":
            return tuple(args)
        if verb == "run-operation":
            if self.macro_args:
                args.extend(("--args", self.macro_args))
            return tuple(args)
        if self.threads is not None and verb in {"run", "build", "test", "seed", "snapshot", "source-freshness", "compile"}:
            args.extend(("--threads", str(self.threads)))
        if self.fail_fast and verb in {"run", "build", "test", "seed", "snapshot"}:
            args.append("--fail-fast")
        if self.full_refresh and verb in {"run", "build", "seed"}:
            args.append("--full-refresh")
        if self.store_failures and verb in {"test", "build"}:
            args.append("--store-failures")
        if self.model_inputs or self.singular_test and verb != "show":
            args.extend(("--indirect-selection", "empty"))
        elif self.indirect_selection and verb in {"test", "build", "list"}:
            args.extend(("--indirect-selection", self.indirect_selection))
        if verb == "source-freshness":
            args.extend(("--output", str(artifact_dir / "sources.json")))
        if verb not in {"source-freshness"}:
            args.append("--defer" if self.defer else "--no-defer")
            if self.state_path:
                args.extend(("--state", str(self.state_path)))
                if self.defer:
                    args.extend(("--defer-state", str(self.state_path)))
        if self.verb == "show":
            inline = self._preview_inline or _literal_sql(self.preview_sql)
            # Core's default get_limit_sql appends LIMIT, including on SQLite.
            # Apply that cap outside the authored query so its LIMIT/OFFSET,
            # ordering and set operations keep their own semantics. Newlines also
            # keep a final SQL line comment from swallowing the closing bracket.
            inline = "select * from (\n" + inline + "\n) as datapug_preview"
            args.extend(("--inline", inline, "--output", "json", "--limit", str(self.limit)))
        elif not self.project_compile:
            if self.named_selector:
                args.extend(("--selector", self.named_selector))
            elif self.selector:
                args.extend(("--select", *self.selector.split(" ")))
            if self.exclude:
                args.extend(("--exclude", *self.exclude))
        if verb == "list":
            if self.verb in {"seed", "snapshot"}:
                args.extend(("--resource-type", self.verb))
            elif self.verb == "source-freshness":
                args.extend(("--resource-type", "source"))
            args.extend(("--output", "json", "--output-keys", "unique_id"))
        return tuple(args)

    def selection_command(self) -> str:
        """Copy only reviewed selection args, never environment values or private vars."""
        if (self.verb not in _LIST_TYPES and self.verb != "run-operation") or self._needs_graph:
            raise DbtError("Copy is available for reviewed dbt selections and operations.")
        args = (*self.runtime.argv, *replace(self, vars_override="", macro_args="").args)
        if os.name == "nt":
            # PowerShell treats curly single quotes as delimiters too.
            return "& " + " ".join("'" + re.sub("['\u2018\u2019\u201a\u201b]", lambda m: m[0] * 2, arg) + "'" for arg in args)
        return shlex.join(args)

    async def list_nodes(self, *, complete: bool = False) -> tuple[tuple[str, ...], int]:
        """Return display IDs and total, or every ID for scope comparisons and dirty guards."""
        if self.verb not in _LIST_TYPES or self._needs_graph:
            raise DbtError("Choose a dbt selection before previewing nodes.")
        await asyncio.to_thread(_check_state, self.root, self.artifact_dir,
                                str(self.state_path) if self.state_path else "", self.defer)
        events = _Events("list", self.limit, None)
        events.resource_types = _LIST_TYPES[self.verb]
        if not complete:
            events.list_limit = _LIST_PREVIEW_LIMIT
        with tempfile.TemporaryDirectory(prefix="datapug-dbt-list-") as directory:
            temp = Path(directory).resolve()
            if self.state_path:
                await asyncio.to_thread(_prepare_list_target, self, temp / "target")
            code = await _execute(self, self._args(temp / "target", temp / "logs", list_nodes=True), events)
        if code:
            raise DbtError(events.failure())
        if events.list_count > _LIST_LIMIT:
            raise DbtError(f"dbt ls exceeds the {_LIST_LIMIT:,}-node review limit. Narrow the selection and preview again.")
        if (not events.invocation or events.conflict or events.invalid_list
                or complete and len(events.listed) != events.list_count):
            raise DbtError("dbt did not return verifiable node IDs. No command was approved.")
        if self.selector_revision is not None:
            await asyncio.to_thread(_check_execution_project, self)
        return tuple(events.listed), events.list_count

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        options = ("STATE", "ARTIFACT_STATE_PATH", "DEFER_STATE", "DEFER", "DEFER_TO_STATE", "FAVOR_STATE",
                   "FAVOR_STATE_MODE", "PARTIAL_PARSE_FILE_PATH", "EXCLUDE", "SELECT", "SELECTOR", "MODELS",
                   "INDIRECT_SELECTION", "RESOURCE_TYPES", "EXCLUDE_RESOURCE_TYPES", "QUIET", "INLINE", "INLINE_DIRECT",
                   "ENABLE_LEGACY_LOGGER", "UPLOAD_TO_ARTIFACTS_INGEST_API", "SEND_ANONYMOUS_USAGE_STATS",
                   "FULL_REFRESH", "FAIL_FAST", "STORE_FAILURES", "THREADS")
        if self.verb == "deps":
            options += ("DOWNLOADS_DIR", "ADD_PACKAGE", "UPGRADE", "LOCK", "PROFILES_DIR")
        for name in options:
            env.pop("DBT_" + name, None)
            env.pop("DBT_ENGINE_" + name, None)
        # Core otherwise imports an unreviewed .env after exec, restoring filtered flags or changing profile defaults.
        env["PYTHON_DOTENV_DISABLED"] = "1"
        env["DBT_SEND_ANONYMOUS_USAGE_STATS"] = "false"
        # Older Core ignores this env var; unlike a CLI option it cannot break startup.
        env["DBT_UPLOAD_TO_ARTIFACTS_INGEST_API"] = "false"
        if self.runtime.uv_run:
            # Strip DataPug's own virtualenv/uv project vars so `uv run dbt` resolves the dbt project cleanly.
            if os.name == "nt":
                unset = {name.upper() for name in _UV_UNSET_ENV}
                for key in [k for k in env if k.upper() in unset]:
                    env.pop(key, None)
            else:
                for name in _UV_UNSET_ENV:
                    env.pop(name, None)
            env.update(self.runtime.uv_env(env.get("PATH", os.defpath), self.root))
        if directory := self.runtime.environment:
            bins = ((directory / "Scripts", directory / "Library" / "bin", directory / "Library" / "mingw-w64" / "bin",
                     directory / "Library" / "usr" / "bin", directory) if os.name == "nt" else (directory / "bin",))
            path = env.get("PATH", os.defpath)
            env["PATH"] = os.pathsep.join((*map(str, bins), path))
        if self.password_provider and self.target and (name := self.target.missing_password_env):
            env[name] = self.password_provider(self)
        return env

    async def execute(self, progress: Callable[[str], None] | None = None, *,
                      node_progress: Callable[[DbtNodeUpdate], None] | None = None) -> DbtRunResult:
        if self.dispatch_guard:
            self.dispatch_guard()
        events = _Events(self.verb, self.limit, progress, node_progress=node_progress,
                         diagnostic_paths=tuple(path for path, _ in self.project_inputs))
        if self.verb == "show":
            if self.model_path and not self.singular_test:  # Singular tests are verified by _check_execution_project.
                await asyncio.to_thread(_verify_show_source, self)
            # Keep even the partial-parse cache, compiled SQL and Core's own log away
            # from the model artifacts (older versions also differ on write-json).
            try:
                with tempfile.TemporaryDirectory(prefix="datapug-dbt-") as directory:
                    temp = Path(directory).resolve()
                    code = await _execute(self, self._args(temp / "target", temp / "logs"), events)
            except OSError:
                raise DbtError("Cannot use a temporary directory for dbt preview. Check its permissions.") from None
            if not code and self.model_path:
                await asyncio.to_thread(_verify_show_source, self)
            return _show_result(code, events)
        if self.verb == "deps":
            # Even `deps` reads legacy config from profiles.yml while resolving flags.
            # An unrelated broken user profile must not prevent installing dependencies.
            with tempfile.TemporaryDirectory(prefix="datapug-dbt-profiles-") as directory:
                code = await _execute(self, (*self.args, "--profiles-dir", str(Path(directory).resolve())), events)
            message = (events.failure() if code else "No dbt packages were declared." if events.no_packages else
                       "dbt deps completed. Project packages are ready.")
            return DbtRunResult(code, message=message)
        if self.verb == "debug":
            await asyncio.to_thread(_check_output_files, self.log_dir / "dbt.log")
            code = await _execute(self, self.args, events)
            message = (events.failure() if code else "dbt debug passed; the target connection works."
                       if events.debug_passed and not events.conflict else "dbt returned no verified connection check.")
            if (code and not events.conflict and _SETUP_PROFILE in events.issues and not self.password_provider
                    and self.target and (name := self.target.missing_password_env)):
                message = (f"PostgreSQL password variable {name} is not set. Set it before starting DataPug "
                           "or run dbt debug from the paired PostgreSQL workspace to use its saved login.")
            return DbtRunResult(code, message=message)

        if self._needs_graph:
            # Core applies '+' before intersecting selectors, so adding it to a
            # package/path intersection could also select another package's relatives.
            with tempfile.TemporaryDirectory(prefix="datapug-dbt-graph-") as directory:
                temp = Path(directory).resolve()
                parse = replace(self, verb="parse", artifact_dir=temp / "target", log_dir=temp / "logs")
                parsed = _Events("parse", self.limit, progress)
                code = await _execute(parse, parse.args, parsed)
                if code:
                    return DbtRunResult(code, message=parsed.failure())
                selectors = await asyncio.to_thread(_model_graph_selection, self, parse.artifact_dir, parsed)
            args = replace(self, selector=" ".join(selectors)).args
        else:
            args = self.args
        before = await asyncio.to_thread(_before_run, self)
        if self.dispatch_guard:
            self.dispatch_guard()
        code = await _execute(self, args, events)
        if self.dispatch_guard:
            self.dispatch_guard()
        if self.verb == "list":
            await asyncio.to_thread(_check_execution_project, self)
            if code:
                return DbtRunResult(code, message=events.failure())
            if (not events.invocation or events.conflict or events.invalid_list or not self.selected_ids
                    or events.list_count != len(self.selected_ids) or set(events.listed) != set(self.selected_ids)
                    or await asyncio.to_thread(_compile_inputs, self) != before.inputs):
                return DbtRunResult(code, message="dbt list did not verify the exact saved models.")
            return DbtRunResult(code, listed_ids=tuple(events.listed), invocation_id=events.invocation)
        if self.verb == "parse":
            return await asyncio.to_thread(_parse_result, self, before, code, events)
        if self.verb == "source-freshness":
            return await asyncio.to_thread(_source_freshness_result, self, before, code, events)
        if self.verb == "run-operation":
            return await asyncio.to_thread(_run_operation_result, self, before, code, events)
        return await asyncio.to_thread(_run_result, self, before, code, events)


def _check_state(root: Path, output: Path, value: str, defer: bool) -> Path | None:
    if not value:
        if defer:
            raise DbtError("Defer requires a local state directory with manifest.json.")
        return None
    try:
        state = _absolute(root, value)
        if (str(state.anchor).startswith("\\\\") or not state.is_dir() or
                any(_linked(item) for item in (state, *state.parents))):
            raise DbtError("Select a real local dbt state directory, not a link or network path.")
        if state == output or output.exists() and state.samefile(output):
            raise DbtError("State input and dbt artifact output must use different directories.")
        if defer:
            manifest = state / "manifest.json"
            if _linked(manifest):
                raise DbtError("The defer manifest must be a regular local manifest.json, not a link.")
            try:
                data = _read_artifact(manifest)
            except (OSError, DbtError):
                data = None
            schema = _object(_object(data).get("metadata")).get("dbt_schema_version")
            if (data is None or not isinstance(schema, str) or not _MANIFEST_SCHEMA.fullmatch(schema)
                    or not isinstance(data.get("nodes"), dict)):
                raise DbtError("Defer requires a readable dbt manifest.json in the state directory.")
        return state
    except (OSError, RuntimeError):
        raise DbtError("Cannot read the dbt state directory. Check its path and permissions.") from None
    except ValueError as exc:
        if isinstance(exc, DbtError):
            raise
        raise DbtError("Choose an absolute or project-relative dbt state directory.") from None


def _state_inputs(state: Path, output: Path) -> tuple:
    # Core can read all three baseline files and the current freshness input, even for a named selector.
    stamps = []
    for path in (state / "manifest.json", state / "run_results.json", state / "sources.json", output / "sources.json"):
        if any(_linked(part) for part in (path, *path.parents)):
            raise DbtError("Reviewed state and freshness inputs must be regular local files, not links.")
        try:
            info = path.stat()
        except FileNotFoundError:
            stamps.append(None)
            continue
        except OSError:
            raise DbtError("Cannot read the state or freshness inputs. Check their permissions.") from None
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_ARTIFACT:
            raise DbtError("Reviewed state and freshness inputs must be regular files within the 32 MiB artifact limit.")
        stamps.append(_stat_key(info))
    return tuple(stamps)


def _check_state_inputs(run: DbtRun) -> None:
    if run.state_path and _state_inputs(run.state_path, run.artifact_dir) != run.state_inputs:
        raise DbtError("The reviewed state or freshness inputs changed. Preview the selection again.")


def _prepare_list_target(run: DbtRun, target: Path) -> None:
    _check_state_inputs(run)
    stamp = run.state_inputs[-1]
    if stamp is None:
        return
    path = run.artifact_dir / "sources.json"
    try:
        target.mkdir()
        with path.open("rb") as source, (target / path.name).open("xb") as copy:
            if _stat_key(os.fstat(source.fileno()))[:4] != stamp[:4]:
                raise DbtError("The current freshness input changed. Preview the selection again.")
            remaining = stamp[2]
            while remaining and (chunk := source.read(min(remaining, 128 * 1024))):
                copy.write(chunk)
                remaining -= len(chunk)
            if remaining or source.read(1) or not _unchanged(path, stamp):
                raise DbtError("The current freshness input changed. Preview the selection again.")
    except OSError:
        raise DbtError("Cannot copy the current sources.json into the isolated preview target.") from None


def _selection_tokens(value: str) -> tuple[str, ...]:
    if len(value) <= 4096 and all(c.isprintable() for c in value):
        tokens = tuple(value.split())
        if len(tokens) <= 64 and all(_SELECTION_TOKEN.fullmatch(token) for token in tokens):
            return tokens
    raise DbtError("Use space-separated dbt selection tokens (up to 64); flags, shell syntax and control characters are not allowed.")


def _deps_directory(project: DbtFiles) -> Path:
    # dbt removes the whole packages-install-path, even with no packages declared.
    value = project.config.get("packages-install-path", "dbt_packages")
    if not _literal(value):
        raise DbtError("dbt deps requires a literal project-relative packages-install-path.")
    directory = project._path(value)
    relative = directory.relative_to(project.root)
    if not relative.parts or any(part.startswith(".") for part in relative.parts):
        raise DbtError("dbt deps cannot replace the project root or a hidden directory.")
    for key, default in (("model-paths", "models"), ("test-paths", "tests"), ("macro-paths", "macros"),
                         ("analysis-paths", "analyses"), ("snapshot-paths", "snapshots"), ("seed-paths", "seeds")):
        paths = project.config.get(key, [default])
        if not isinstance(paths, list) or any(not _literal(path) for path in paths):
            raise DbtError("dbt deps requires literal project source directories.")
        for path in paths:
            protected = project._path(path)
            if directory.is_relative_to(protected) or protected.is_relative_to(directory):
                raise DbtError("dbt deps cannot replace project source directories.")
    if directory.exists() and (not directory.is_dir() or relative.name not in {"dbt_packages", "dbt_modules"}
                               and next(directory.iterdir(), None) is not None):
        raise DbtError("Refusing to replace a nonempty custom package directory. Use a dedicated dbt_packages directory.")
    _check_output_files(*(project.root / name for name in ("packages.yml", "dependencies.yml", "package-lock.yml")))
    return directory


def prepare_dbt_query_preview(home: str, path: str, query: str, settings: DbtTargetSettings, *,
                              runtime_path: str = "", limit: int = 50, vars_override: str = "",
                              cte_name: str | None = None) -> DbtRun:
    """Preview the authored query or one named CTE in its full model context."""
    return prepare_dbt_run(home, path, "", settings, "show-query", runtime_path=runtime_path,
                           preview_sql=query, limit=limit, vars_override=vars_override, cte_name=cte_name)


def prepare_dbt_test_preview(home: str, path: str, query: str, settings: DbtTargetSettings, *,
                             runtime_path: str = "", limit: int = 50, vars_override: str = "") -> DbtRun:
    """Query an editor selection from a singular test, using the configured dbt target."""
    return prepare_dbt_run(home, path, "", settings, "show-test", runtime_path=runtime_path,
                           preview_sql=query, limit=limit, vars_override=vars_override)


def _chat_runtime(run: DbtRun) -> DbtRuntime:
    runtime = run.runtime
    if os.name != "nt" or (len(runtime.argv) != 1 and not runtime.uv_run):
        return runtime  # POSIX exec, bundled Python, and the pinned uv runtime already preserve argv.
    # Click's Windows console entry point can replace a reviewed selector with local filenames,
    # even without a shell. A method-qualified glob (e.g. fqn:*) cannot be a Windows filename.
    if not any("$" in arg or "%" in arg or arg.startswith("~") or
               (":" not in arg or arg[1:2] == ":") and any(ch in arg for ch in "*?[") for arg in run.args):
        return runtime
    if runtime.uv_run:
        return replace(runtime, argv=(*runtime.argv[:-1], "python", *_CLI_ARGS))
    directory = runtime.environment
    if directory and Path(runtime.argv[0]).name.lower() == "dbt.exe":
        for python in (directory / "Scripts/python.exe", directory / "python.exe"):
            if _native_dbt(python):
                return replace(runtime, argv=(str(python), *_CLI_ARGS))
    raise DbtError("Choose a dbt Python environment in Workspace Settings to pass this selection literally on Windows.")


def prepare_chat_dbt_run(home: str, settings: DbtTargetSettings,
                         command: Literal["run", "build", "compile", "test", "debug"], *, scope: str,
                         selection: str = "", current_path: str = "", runtime_path: str = "") -> DbtRun:
    """Bind an explicit chat action to saved project files and the workspace target."""
    if command not in ("run", "build", "compile", "test", "debug"):
        raise DbtError("Choose dbt run, build, compile, test or debug.")
    if command == "debug" and scope != "project":
        raise DbtError("dbt debug checks the project's target, not a model selection.")
    if not isinstance(selection, str) or not isinstance(current_path, str):
        raise DbtError("Choose a saved model, a dbt selection, or the whole project explicitly.")
    project = DbtFiles(home)
    revision = ""
    if scope == "current" and current_path and not selection:
        revision = project.read(current_path).revision
    elif scope == "project" and not (selection or current_path):
        # Without an explicit selection dbt may substitute a default from selectors.yml.
        selection = "" if command == "debug" else "fqn:*"
    elif scope != "selection" or not selection.strip() or current_path:
        raise DbtError("Choose a saved model, a dbt selection, or the whole project explicitly.")
    run = prepare_dbt_run(home, current_path, revision, settings, command, select=selection,
                          runtime_path=runtime_path, compile_report=command == "compile")
    if run.target is None:
        raise DbtError("Choose a resolved workspace dbt target before running a chat action.")
    return replace(run, runtime=_chat_runtime(run), project_inputs=dbt_project_inputs(project))


def prepare_dbt_run(home: str, path: str, revision: str, settings: DbtTargetSettings,
                    command: DbtModelCommand, *, runtime_path: str = "", named_selector: str = "",
                    state_path: str = "", defer: bool = False, preview_sql: str = "", limit: int = 50,
                    vars_override: str = "", select: str = "", exclude: str = "", cte_name: str | None = None,
                    compile_report: bool = False, full_refresh: bool = False, threads: int | None = None,
                    fail_fast: bool = False, store_failures: bool = False,
                    indirect_selection: IndirectSelection | None = None,
                    macro_name: str = "", macro_args: str = "",
                    allow_unselected: bool = False) -> DbtRun:
    if cte_name is not None and command != "show-query":
        raise DbtError("A highlighted CTE can only be used with an authored query preview.")
    if threads is not None and (type(threads) is not int or not 1 <= threads <= 64):
        raise DbtError("dbt --threads must be a whole number from 1 to 64.")
    if indirect_selection is not None and indirect_selection not in INDIRECT_SELECTION_MODES:
        raise DbtError("Choose an indirect selection mode: eager, cautious, buildable, or empty.")
    if full_refresh and command not in {*MODEL_RUN_SCOPES, "build", "seed"}:
        raise DbtError("--full-refresh is only supported on dbt run, build, and seed.")
    if fail_fast and command not in {*MODEL_RUN_SCOPES, "build", "test", "build-test", "test-file", "seed", "snapshot"}:
        raise DbtError("--fail-fast is only supported on dbt run, build, test, seed, and snapshot.")
    if store_failures and command not in {"test", "build", "build-test", "test-file"}:
        raise DbtError("--store-failures is only supported on dbt test and build.")
    if indirect_selection is not None and command not in {"test", "build"}:
        raise DbtError("--indirect-selection is only supported on dbt test and build.")
    clean_macro = macro_name.strip()
    clean_macro_args = validate_run_vars(macro_args) if macro_args and macro_args.strip() else ""
    if command == "run-operation":
        if not clean_macro or not _MACRO_NAME.fullmatch(clean_macro):
            raise DbtError("Enter a valid dbt macro name (macro_name or package.macro_name) for run-operation.")
        if path or revision or named_selector or select or exclude or state_path or defer or preview_sql:
            raise DbtError("dbt run-operation takes a macro name, optional --args, and optional --vars without selectors or state.")
    elif clean_macro or clean_macro_args:
        raise DbtError("Macro name and --args are only used with dbt run-operation.")
    vars_override = validate_run_vars(vars_override)
    include, omit = _selection_tokens(select), _selection_tokens(exclude)
    if (include or omit) and (named_selector or path or revision or
                              command not in _LIST_TYPES and not (command == "compile" and include)):
        raise DbtError("Use either a named selector or a separate ad hoc dbt selection for run, build, test, seed, snapshot, source freshness, or compile.")
    if command == "compile-project" and (path or revision or named_selector or state_path or defer or vars_override):
        raise DbtError("Compile Project uses all saved project files and the workspace target's default variables.")
    if command == "parse" and (path or revision or named_selector or state_path or defer or preview_sql or vars_override):
        raise DbtError("Parse uses the saved project and the selected target without execution overrides.")
    if command == "source-freshness" and (path or revision or state_path or defer or preview_sql):
        raise DbtError("dbt source freshness uses optional source selectors and variables without state/defer or a model file.")
    project = DbtFiles(home)
    if project.config_error:
        raise DbtError("Invalid dbt_project.yml. Fix its YAML before running dbt.")
    try:
        # deps never needs a profile; inspect it only to choose an automatic adapter runtime.
        skip_profile = (command == "deps" and bool(runtime_path)) or (
            command == "debug" and not settings.override and not _literal(project.config.get("profile")))
        target = None if skip_profile else settings.resolve(project.root, project.config)
    except DbtError:
        if command != "deps" and not (command == "debug" and not settings.override
                                      and not (settings.profiles_directory(project.root) / "profiles.yml").exists()):
            raise DbtError("Cannot select a dbt target. Check the profiles.yml path, YAML, profile and target settings.") from None
        target = None
    runtime = find_dbt_runtime(project.root, runtime_path, target=target)
    if command == "deps":
        if path or revision or named_selector or state_path or defer or vars_override or preview_sql:
            raise DbtError("dbt deps installs only the project's declared packages.")
        directory = _deps_directory(project)
        logs = project._path("logs")
        _check_output_files(logs / "dbt.log")
        return DbtRun(project.root, "deps", "", None, directory, logs, runtime, package=project.name,
                      project_revision=project.config_revision)
    if target is None and command != "debug":
        raise DbtError("No dbt profile found. Check profile: in dbt_project.yml and Path to dbt Profiles in Workspace Settings.")
    try:
        artifact_dir = _artifact_directory(project.config, target)
        # Don't publish override-specific compiled SQL or relations as workspace defaults.
        if vars_override and command not in {"debug", "show", "show-test", "show-query"}:
            artifact_dir /= ".datapug-vars"
        output = project._path(artifact_dir.as_posix())
        logs = project._path(project.config.get("log-path", "logs"))
    except DbtError:
        raise DbtError("Set target-path and log-path to safe project-relative directories in dbt_project.yml.") from None
    selector = ""
    model_path = ""
    version_id = ""
    singular_test = command in {"build-test", "test-file", "show-test"}
    if singular_test and (named_selector or state_path or defer or preview_sql and command != "show-test"):
        raise DbtError("Run a saved singular SQL test without a selector, state, or inline SQL override.")
    if command in {"show", "show-query", "debug"} and (named_selector or state_path or defer):
        raise DbtError("Selectors and state cannot be used with dbt debug or inline preview.")
    preview_inline = ""
    if command in {"show", "show-test", "show-query"}:
        if not preview_sql.strip() or "\0" in preview_sql:
            raise DbtError("Preview requires a nonempty SQL query without NUL characters.")
        if cte_name is None and len(preview_sql) > 24_000:
            raise DbtError("This SQL is too long for an inline dbt preview. Preview a smaller query.")
        if type(limit) is not int or not 1 <= limit <= _PREVIEW_MAX:
            raise DbtError(f"The dbt preview limit must be between 1 and {_PREVIEW_MAX} rows.")
        if command == "show-query" and path:
            if Path(path).suffix.lower() == ".sql" and project.model(path) is not None:
                revision = project.read(path).revision
            else:
                revision = _check_test_file(project, path)
                singular_test = True
        elif command == "show-test":
            revision = _check_test_file(project, path)
        if command in {"show-test", "show-query"}:
            assert target is not None
            preview_inline = query_preview_inline(preview_sql, project, target, vars_override, cte_name=cte_name)
        else:
            assert target is not None
            query, _ = dbt_preview_query(preview_sql, target.adapter)
            preview_inline = _literal_sql(query)
        if len(preview_inline.encode("utf-16-le", "surrogatepass")) > 48_000:
            raise DbtError("This SQL is too long for an inline dbt preview. Preview a smaller query.")
    if named_selector:
        if command not in {"run", "build", "test", "seed", "snapshot", "source-freshness"} or path or revision:
            raise DbtError("Use a named selector without a model for dbt run, build, test, seed, snapshot, or source freshness.")
        if named_selector not in dbt_named_selectors(project):
            raise DbtError("Choose a named selector from selectors.yml.")
        selector = named_selector
    elif include or omit:
        selector = " ".join(include)
    elif command in {"show-test", "show-query"}:
        model_path = path
    elif singular_test:
        _check_test_file(project, path, revision)
        if not isinstance(project.name, str) or not _SELECTOR_NAME.fullmatch(project.name) or not _selector_literal(path):
            raise DbtError("This test path or package contains a dbt selector operator and cannot be selected literally.")
        selector = f"package:{project.name},path:{path},test_type:singular"
        model_path = path
    elif command in {"seed", "snapshot"} and not path and not revision:
        pass  # Standalone seed/snapshot executes all seeds/snapshots in the project.
    elif allow_unselected and command in {"run", "build", "test"} and not path and not revision:
        pass  # Explicit full-project CLI invocation (e.g. `dbt run` / `dbt build` / `dbt test`).
    elif command not in {"debug", "compile-project", "parse", "source-freshness", "run-operation"} and (command != "show" or path or revision):
        if command in {"seed", "snapshot"}:
            _check_source(project, path, revision)
            if not isinstance(project.name, str) or not _SELECTOR_NAME.fullmatch(project.name) or not _selector_literal(path):
                raise DbtError("This resource path or package contains a dbt selector operator and cannot be selected literally.")
            model_path = path
            selector = f"package:{project.name},path:{path}"
        else:
            model = project.model(path)
            if model is None:
                raise DbtError("Open a dbt model under the project's configured model-paths.")
            model_path = path
            _check_source(project, model_path, revision)
            if command != "show":
                package = project.name
                if not isinstance(package, str) or not _SELECTOR_NAME.fullmatch(package) or not _selector_literal(path):
                    raise DbtError("This model path or package contains a dbt selector operator and cannot be selected literally.")
                selector = f"package:{package},path:{path}"
                if model.version:
                    versioned = f"{model.name}.v{model.version}"
                    if not _SELECTOR_NAME.fullmatch(versioned):
                        raise DbtError("This model version cannot be used as a literal dbt selector.")
                    selector += f",fqn:{versioned}"
                    version_id = f"model.{package}.{versioned}"
                if command == "compile" and not compile_report and Path(model_path).suffix.lower() != ".sql":
                    raise DbtError("Compiled SQL is available only for SQL models.")
    state = _check_state(project.root, output, state_path, defer)
    debug_profiles = settings.profiles_directory(project.root) if target is None else None
    verb = "compile" if command == "compile-project" else "run" if command in MODEL_RUN_SCOPES else command
    if command in {"show-test", "show-query"}:
        verb = "show"
    elif singular_test:
        verb = {"build-test": "build", "test-file": "test"}[command]
    return DbtRun(project.root, verb, selector, target, output,
                  logs, runtime, model_path, revision, named_selector, state, defer, preview_sql, limit, debug_profiles,
                  _preview_inline=preview_inline,
                  vars_override=vars_override, model_scope=command if command in MODEL_RUN_SCOPES else "run", package=project.name,
                  version_id=version_id, project_revision=project.config_revision, exclude=omit, singular_test=singular_test,
                  state_inputs=_state_inputs(state, output) if state else (),
                  compile_report=command == "compile" and (compile_report or bool(include)),
                  full_refresh=full_refresh, threads=threads, fail_fast=fail_fast,
                  store_failures=store_failures, indirect_selection=indirect_selection,
                  macro_name=clean_macro, macro_args=clean_macro_args)


def _selector_literal(value: str) -> bool:
    # CLI splits on spaces and commas; path/file methods interpret glob syntax.
    return bool(value) and not any(ch.isspace() or ch in ",*?[]" for ch in value) and not value.endswith("+")


def _model_fqn_index(nodes: dict[str, Any]) -> tuple[Counter[tuple[str, str]], set[tuple[str, str]]]:
    fqns: Counter[tuple[str, str]] = Counter()
    prefixes: set[tuple[str, str]] = set()
    for node in nodes.values():
        if not isinstance(node, dict) or node.get("resource_type") != "model":
            continue
        fqn, package = node.get("fqn"), node.get("package_name")
        if isinstance(package, str) and isinstance(fqn, list) and fqn and all(isinstance(part, str) for part in fqn):
            name = ".".join(fqn)
            fqns[package, name] += 1
            pieces = name.split(".")
            prefixes.update((package, ".".join(pieces[:end])) for end in range(1, len(pieces)))
            if len(fqn) > 1:
                unscoped = ".".join(fqn[1:]).split(".")
                prefixes.add((package, fqn[-1]))
                prefixes.update((package, ".".join(unscoped[:end])) for end in range(1, len(unscoped) + 1))
    return fqns, prefixes


def _unique_model_fqn(
    node: dict[str, Any],
    package: str,
    fqns: Counter[tuple[str, str]],
    prefixes: set[tuple[str, str]],
) -> str:
    fqn = node.get("fqn")
    if (not isinstance(fqn, list) or not fqn
            or any(not isinstance(part, str) or not _SELECTOR_NAME.fullmatch(part) for part in fqn)):
        return ""
    name = ".".join(fqn)
    if fqns[package, name] != 1 or (package, name) in prefixes:
        return ""
    return name


def _disabled_matches(manifest: dict[str, Any], package: str, model_path: str, root_type: str) -> bool:
    disabled = manifest.get("disabled")
    if not isinstance(disabled, dict):
        return False
    norm_target = os.path.normcase(model_path)
    for entries in disabled.values():
        items = entries if isinstance(entries, list) else (entries,)
        for node in items:
            if not isinstance(node, dict):
                continue
            if node.get("package_name") != package or node.get("resource_type") != root_type:
                continue
            path = _original_path(node)
            if path == model_path or (os.name == "nt" and os.path.normcase(path) == norm_target):
                return True
    return False


def _dbt_ignored(project_root: Path, relative: str) -> bool:
    try:
        ignored = DbtIgnore(DbtFiles(project_root), warn=lambda _: None)
        path = PurePosixPath(relative)
        return (ignored._dbt.match_file(relative)
                or any(ignored._dbt.match_file(parent.as_posix() + "/") for parent in path.parents if parent.parts))
    except (DbtError, OSError, ValueError):
        return False


def _model_graph_selection(run: DbtRun, directory: Path, events: _Events) -> tuple[str, ...]:
    try:
        if not events.invocation or events.conflict:
            raise DbtError("dbt parse did not report a verifiable invocation ID; nothing was run.")
        manifest_path = directory / "manifest.json"
        artifact = _read_current(manifest_path, parse=True)
        if not artifact or not (manifest := artifact[1]):
            if not manifest_path.exists():
                raise DbtError("dbt parse did not produce a fresh manifest.json; nothing was run.")
            raise DbtError("Cannot read the fresh manifest.json produced by dbt parse; nothing was run.")
        try:
            header = _metadata(manifest, _MANIFEST_SCHEMA, events.invocation)
        except ValueError:
            raise DbtError("The fresh dbt manifest did not match this dbt parse invocation or schema version; nothing was run.") from None
        actual_project = header.get("project_name")
        if actual_project != run.package:
            raise DbtError(
                f"Fresh dbt manifest project {actual_project!r} does not match dbt_project.yml name {run.package!r}; nothing was run."
            )
        nodes = manifest.get("nodes")
        if not isinstance(nodes, dict):
            raise DbtError("Fresh dbt manifest is missing its nodes map; nothing was run.")
        # Core's path selector globs against the *active* project's filesystem, even
        # for dependencies. For package models verify a unique literal file selector.
        matches: Counter[tuple[str, str]] = Counter()
        roots: list[str] = []
        folded_roots: list[str] = []
        norm_model_path = os.path.normcase(run.model_path)
        root_type = "test" if run.singular_test else "model"
        for key, node in nodes.items():
            if not isinstance(key, str) or not isinstance(node, dict):
                continue
            kind, package = node.get("resource_type"), node.get("package_name")
            if not isinstance(kind, str) or not isinstance(package, str):
                continue
            path = _original_path(node)
            if package == run.package and kind == root_type:
                if path == run.model_path:
                    roots.append(key)
                elif os.name == "nt" and os.path.normcase(path) == norm_model_path:
                    folded_roots.append(key)
            if kind != "model":
                continue
            if package == run.package:
                if run.singular_test:
                    matches[(package, os.path.normcase(path))] += 1
            else:
                file = Path(path)
                for name in (file.name, file.stem):
                    matches[(os.path.normcase(package), os.path.normcase(name))] += 1
        if not roots and os.name == "nt":
            roots = folded_roots
        if not roots:
            if _disabled_matches(manifest, run.package, run.model_path, root_type):
                raise DbtError(
                    f"Cannot run {run.model_path}: this {root_type} is disabled in dbt's manifest (enabled: false); nothing was run."
                )
            if _dbt_ignored(run.root, run.model_path):
                raise DbtError(
                    f"Cannot run {run.model_path}: it is excluded by .dbtignore; nothing was run."
                )
            raise DbtError(
                f"dbt parse did not include {run.model_path} in the fresh manifest "
                "(check model-paths, .dbtignore, and dbt_project.yml); nothing was run."
            )
        if len(roots) > 1:
            raise DbtError(
                f"Multiple manifest {root_type}s matched {run.model_path} ({', '.join(roots[:4])}); nothing was run."
            )
        if run.version_id and roots[0] != run.version_id:
            raise DbtError(
                f"Manifest version mismatch for {run.model_path}: expected {run.version_id}, found {roots[0]}; nothing was run."
            )
        selected = [run.selector]
        relatives: dict[str, None] = {}
        directions = (("parent_map", "child_map") if run.model_scope == "run-with-both" else
                      ("parent_map",) if run.model_scope == "run-with-deps" or run.singular_test else ("child_map",))
        # Walk each direction independently: a shared ancestor must not pull in siblings.
        for direction in directions:
            graph = manifest.get(direction)
            if not isinstance(graph, dict):
                raise DbtError(f"Fresh dbt manifest is missing {direction}; nothing was run.")
            if roots[0] not in graph or not isinstance(graph[roots[0]], list):
                raise DbtError(f"Fresh dbt manifest {direction} is missing {roots[0]}; nothing was run.")
            visited = {roots[0]}
            pending = [roots[0]]
            while pending:
                current = pending.pop()
                if current not in graph:
                    # dbt-core's build_node_edges may reference non-graph/disabled/external IDs.
                    continue
                adjacent = graph[current]
                if not isinstance(adjacent, list):
                    raise DbtError(f"Fresh dbt manifest {direction} entry for {current} is invalid; nothing was run.")
                for key in adjacent:
                    if isinstance(key, str) and key not in visited:
                        visited.add(key)
                        pending.append(key)
                        relatives[key] = None
        fqn_index: tuple[Counter[tuple[str, str]], set[tuple[str, str]]] | None = None
        for key in relatives:
            node = nodes.get(key)
            if not isinstance(node, dict) or node.get("resource_type") != "model":
                continue  # Traverse all edges, but dbt run only materializes models.
            package, path = node.get("package_name"), _original_path(node)
            if not isinstance(package, str) or not _SELECTOR_NAME.fullmatch(package):
                raise DbtError(f"Cannot select related model {key}: invalid package name {package!r}; nothing was run.")
            if Path(path).suffix.lower() not in {".sql", ".py"}:
                raise DbtError(f"Cannot select related model {key}: unsupported source path {path!r}; nothing was run.")
            needs_type = run.singular_test
            if package == run.package:
                criterion = f"path:{path}"
                if (run.singular_test and matches[(package, os.path.normcase(path))] != 1) or not _selector_literal(criterion):
                    if fqn_index is None:
                        fqn_index = _model_fqn_index(nodes)
                    fqn_name = _unique_model_fqn(node, package, *fqn_index)
                    if fqn_name and _selector_literal(f"fqn:{fqn_name}"):
                        criterion = f"fqn:{fqn_name}"
                        needs_type = True
                    else:
                        raise DbtError(
                            f"Cannot select related model {path!r} literally because its path contains whitespace "
                            "or dbt selector characters; nothing was run."
                        )
            else:
                if package == "this":
                    raise DbtError(f"Cannot select related model {key} from package 'this'; nothing was run.")
                name = Path(path).name
                criterion = f"file:{name}"
                if matches[(os.path.normcase(package), os.path.normcase(name))] != 1 or not _selector_literal(criterion):
                    if fqn_index is None:
                        fqn_index = _model_fqn_index(nodes)
                    fqn_name = _unique_model_fqn(node, package, *fqn_index)
                    if fqn_name and _selector_literal(f"fqn:{fqn_name}"):
                        criterion = f"fqn:{fqn_name}"
                        needs_type = True
                    else:
                        raise DbtError(
                            f"Cannot select related package model {key} ({path!r}) unambiguously; nothing was run."
                        )
            selector = f"package:{package},{criterion}"
            selected.append(f"{selector},resource_type:model" if needs_type else selector)
        return tuple(selected)
    except DbtError:
        raise
    except (KeyError, TypeError, ValueError):
        raise DbtError("Cannot identify the exact selection in this project's fresh dbt manifest; nothing was run.") from None


def _check_test_file(project: DbtFiles, path: str, revision: str | None = None) -> str:
    # Use the same offline resource classification as the editor, not just an extension or folder name.
    if Path(path).suffix.lower() == ".sql":
        index = DbtIndex(project, {}, include_artifact=False)
        if any(node.kind == "test" and node.path == path for node in index.for_path(path)):
            current = project.read(path).revision
            if current and (revision is None or revision == current):
                return current
            raise DbtError("The test file changed on disk. Reload it before running dbt.")
    raise DbtError("Open a saved, indexed singular SQL test in this project's configured test-paths.")


def _verify_show_source(run: DbtRun) -> None:
    _check_source(DbtFiles(run.root), run.model_path, run.source_revision)


def _check_source(project: DbtFiles, path: str, revision: str) -> DbtFile:
    try:
        document = project.read(path)
        if document.revision == revision:
            return document
    except DbtError:
        pass
    raise DbtError("The model changed on disk. Reload it before running dbt.")


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def dbt_row_count(value: object) -> int | None:
    # DB-API adapters can return -1 for an unknown count (not zero affected rows).
    return value if type(value) is int and 0 <= value < 2**63 else None


def dbt_execution_time(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 2**31:
        return float(value)
    return None


def _node_metrics(result: dict) -> tuple[int | None, float | None]:
    return (dbt_row_count(_object(result.get("adapter_response")).get("rows_affected")),
            dbt_execution_time(result.get("execution_time")))


def _classification(value: object) -> str:
    """Recognize common error classes without ever returning matching input."""
    if not isinstance(value, str):
        return ""
    text = value[:8192].casefold()
    if "env var required" in text or "required but not provided" in text and "env var" in text:
        return "Set the required environment variables in the shell that starts datapug."
    if "could not find adapter type" in text or "error importing adapter" in text or "invalid adapter type" in text:
        return "Install the profile's dbt adapter in the selected dbt runtime."
    if "password authentication failed" in text or "authentication failed" in text or "invalid credentials" in text:
        return "Authentication failed. Check the target credentials and environment variables."
    if any(token in text for token in ("connection refused", "connection timed out", "could not translate host name",
                                       "could not resolve host", "network is unreachable")):
        return "Could not reach the database. Check the target host, port and network access."
    if "certificate verify failed" in text or "ssl error" in text:
        return "Check the database target's TLS settings and certificates."
    if "permission denied" in text or "insufficient privilege" in text:
        return "Check the target role's privileges on the database objects used by this node."
    if "incomplete input" in text:
        return "Incomplete SQL query. Check for an unfinished expression, clause or parenthesis."
    if "syntax error" in text or "sqlstate 42601" in text:
        match = re.search(r'\b(?:near|at or near)\s+"([^"]{1,16})"', text)
        if match:
            # Only fixed grammar tokens may leave this boundary: identifiers,
            # literals, SQL fragments and other adapter output can hold secrets.
            token = match[1]
            if token in {"select", "from", "where", "join", "on", "group", "having", "order", "limit", "offset", "union", "with", "as"}:
                return f"SQL syntax error near {token.upper()}. Check that clause and the expression immediately before it."
            if token == ";":
                return "SQL syntax error at a statement terminator (;). Run one query without an embedded terminator."
            if token == ")":
                return "SQL syntax error at a closing parenthesis. Check for an empty expression or unmatched parentheses."
        return "Check SQL syntax in the node and its macros."
    if re.search(r'\bcolumn [^\r\n]{1,256} does not exist\b|\bno such column:|\bsqlstate 42703\b', text):
        return "Column not found. Check the columns and aliases in the node's compiled SQL."
    if re.search(r'\brelation [^\r\n]{1,256} does not exist\b|\bno such table:|\bsqlstate 42p01\b', text):
        return "Relation not found. Check the compiled database, schema and upstream models for this target."
    if "dbt deps" in text and ("packages" in text or "dependencies" in text):
        return "Install the project's dependencies with dbt deps in the selected runtime."
    if any(token in text for token in ("yaml syntax", "error parsing", "parsing error", "invalid models config",
                                        "invalid sources config", "schema validation", "mapping values are not allowed",
                                        "could not find expected ':'", "while parsing a", "duplicate key")):
        return "Invalid YAML structure. Check indentation, duplicate keys and the model/source/test declarations."
    if ("depends on a node named" in text or "depends on a source named" in text
            or "was not found" in text and ("source" in text or "ref" in text)):
        return "Unresolved dbt reference. Check ref/source names, versions, packages and enabled model declarations."
    if "compilation error" in text or "jinja" in text or "undefined" in text:
        return "dbt template compilation failed. Check model Jinja, macro arguments and declared variables."
    return ""


_STARTUP = {
    ("MainReportVersion", "A001"): "dbt Core started.",
    ("AdapterRegistered", "E034"): "Database adapter loaded.",
    ("FoundStats", "W006"): "Project graph loaded.",
}
DBT_STARTUP_MESSAGES = tuple(_STARTUP.values())
_PROGRESS = {**_STARTUP, ("StatsLine", "Z023"): "dbt finished processing the selection."}
_START_EVENT = ("MainReportVersion", "A001")
_NODE_BEGIN = {("LogStartLine", "Q011"), ("NodeStart", "Q024")}
_NODE_END = ("NodeFinished", "Q025")
_NODE_SKIP = ("SkippingDetails", "Q034")
_NODE_RESULTS = {("LogModelResult", "Q012"): {"model"}, ("LogTestResult", "Q007"): {"test", "unit_test"},
                 ("LogSeedResult", "Q016"): {"seed"}, ("LogSnapshotResult", "Q015"): {"snapshot"},
                 ("LogFunctionResult", "Q047"): {"function"}}
_TERMINAL = {"success", "pass", "fail", "error", "skipped", "warn"}
_SHOW_EVENT = ("ShowNode", "Q041")
_DEBUG_EVENT = ("DebugCmdOut", "Z047")
_DEBUG_RESULT = ("DebugCmdResult", "Z048")
_CORE_ERROR = ("MainEncounteredError", "Z002")
_PROFILE_ERROR = ("LogDbtProfileError", "A011")
_PROJECT_ERROR = ("LogDbtProjectError", "A009")
_SETUP_PROFILE = "Check the selected profile and target in profiles.yml, and the shell environment."
_SETUP_PROJECT = "Check dbt_project.yml and the project's required dbt Core version."
_SETUP_CONNECTION = "Could not connect to the database. Check the target credentials and network access."


class _Events:
    def __init__(self, verb: str, limit: int, progress: Callable[[str], None] | None, *,
                 node_progress: Callable[[DbtNodeUpdate], None] | None = None,
                 diagnostic_paths: tuple[str, ...] = ()) -> None:
        self.verb = verb
        self.limit = limit
        self.progress = progress
        self.node_progress = node_progress if verb in _LIST_TYPES else None
        self.node_updates: dict[str, DbtNodeUpdate] = {}
        self.invocation = ""
        self.conflict = False
        self.preview: tuple[dict[str, Any], ...] | None = None
        self.seen_preview = False
        self.debug_passed = False
        self.issues: dict[str, None] = {}
        self.last_progress = ""
        self.listed: list[str] = []
        self.list_count = 0
        self.list_limit = _LIST_LIMIT
        self.resource_types: set[str] | None = None  # Manual list previews filter to the proposed command's types.
        self.invalid_list = False
        self.no_packages = False
        self.route: PostgresRoute | None = None
        self.diagnostic_paths = diagnostic_paths
        self.error_details: list[str] = []

    def _progress(self, text: str) -> None:
        if self.progress is not None and text != self.last_progress:
            self.last_progress = text
            self.progress(text)

    def _node(self, key: tuple[str, str], data: dict) -> None:
        if self.node_progress is None:
            return
        info = _object(data.get("node_info"))
        uid = info.get("unique_id")
        if not isinstance(uid, str) or not _NODE_ID.fullmatch(uid):
            return
        parts = uid.split(".")
        kind = parts[0]
        if (len(parts) < 3 or not all(parts) or kind not in _LIST_TYPES[self.verb]
                or info.get("resource_type", kind) != kind):
            return
        rows = elapsed = None
        if key in _NODE_BEGIN:
            status = "running"
        elif key == _NODE_SKIP:
            status = "skipped"
        else:
            result = _object(data.get("run_result")) if key == _NODE_END else data
            if key == _NODE_END:
                status = result.get("status")
            elif kind in _NODE_RESULTS[key]:
                # LogModelResult.status is adapter output (e.g. CREATE VIEW), not a result enum.
                status = info.get("node_status") if kind == "model" else data.get("status")
            else:
                return
            if (not isinstance(status, str) or status not in _TERMINAL
                    or status in {"pass", "warn", "fail"} and kind not in {"test", "unit_test"}):
                return
            rows, elapsed = _node_metrics(result)
        previous = self.node_updates.get(uid)
        if previous is None:
            if len(self.node_updates) >= _LIVE_NODE_LIMIT:
                return
        elif previous.status in _TERMINAL:
            if previous.status != status:
                return
            # NodeFinished can supply metrics missing from the earlier result line.
            if previous.rows_affected is not None:
                rows = previous.rows_affected
            if previous.execution_time is not None:
                elapsed = previous.execution_time
        update = DbtNodeUpdate(uid, status, rows, elapsed)
        if update != previous:
            self.node_updates[uid] = update
            self.node_progress(update)

    def feed(self, line: bytes) -> None:
        if len(line) > _EVENT_LIMIT:
            return
        try:
            event = _object(_json(line))
        except (ValueError, RecursionError):
            return
        info, data = _object(event.get("info")), _object(event.get("data"))
        name, code, invocation = info.get("name"), info.get("code"), info.get("invocation_id")
        if (not isinstance(name, str) or not isinstance(code, str) or not isinstance(invocation, str)
                or not _INVOCATION_ID.fullmatch(invocation)):
            return
        key = name, code
        if key == _START_EVENT:
            if self.invocation and self.invocation != invocation:
                self.conflict = True
            self.invocation = invocation
        if self.conflict or not self.invocation or invocation != self.invocation:
            return
        if key in _PROGRESS:
            self._progress(_PROGRESS[key])
        elif key in _NODE_BEGIN or key == _NODE_SKIP or key == _NODE_END or key in _NODE_RESULTS:
            if self.node_progress is not None:
                self._node(key, data)
            elif key == ("LogStartLine", "Q011"):
                index, total = data.get("index"), data.get("total")
                if type(index) is int and type(total) is int and 0 < index <= total <= 1_000_000:
                    self._progress(f"Processing node {index:,} of {total:,}…")
        elif key == _CORE_ERROR:
            if reason := _classification(data.get("exc")):
                self.issues[reason] = None
            detail = data.get("exc")
            if isinstance(detail, str):
                cleaned = _clean_detail(detail)
                if cleaned and len(self.error_details) < 4 and cleaned not in self.error_details:
                    self.error_details.append(cleaned)
                text = detail[:8192].replace("\\", "/")
                locations = [path for path in self.diagnostic_paths if path in text and path.isprintable()][:8]
                for path in locations:
                    context = text[text.index(path) + len(path):][:160]
                    match = re.search(r"\bline ([1-9][0-9]{0,5})(?:,? column ([1-9][0-9]{0,5}))?\b", context)
                    coordinate = f" line {match[1]}" if match else ""
                    if match and match[2]:
                        coordinate += f", column {match[2]}"
                    self.issues[f"Check saved file {path}{coordinate}."] = None
        elif key in {_PROFILE_ERROR, _PROJECT_ERROR}:
            reason = _classification(data.get("exc")) or (_SETUP_PROFILE if key == _PROFILE_ERROR else _SETUP_PROJECT)
            self.issues[reason] = None
            cleaned = _clean_detail(data.get("exc"))
            if cleaned and len(self.error_details) < 4 and cleaned not in self.error_details:
                self.error_details.append(cleaned)
        elif self.verb == "debug" and key in {_DEBUG_EVENT, _DEBUG_RESULT}:
            self._debug(data.get("msg"), key == _DEBUG_RESULT)
        elif self.verb == "deps" and key == ("DepsNoPackagesFound", "M013"):
            self.no_packages = True
        elif self.verb == "list" and key in {("PrintEvent", "Z052"), ("ListCmdOut", "Z049")}:
            try:
                payload = _json(data["msg"])
                node = payload["unique_id"]
                if not isinstance(node, str) or not _NODE_ID.fullmatch(node) or "." not in node:
                    raise ValueError
            except (ValueError, TypeError, RecursionError, KeyError):
                self.invalid_list = True
            else:
                if self.resource_types is None or node.partition(".")[0] in self.resource_types:
                    self.list_count += 1
                    if len(self.listed) < self.list_limit:
                        self.listed.append(node)
        elif self.verb == "show" and key == _SHOW_EVENT and data.get("is_inline") is True:
            # Second matching preview event makes the result ambiguous, even if
            # either payload is malformed. Do not choose the latest payload.
            self.preview = (None if self.seen_preview or data.get("node_name") != "inline_query"
                            or data.get("output_format") != "json" else _preview(data.get("preview"), self.limit))
            self.seen_preview = True

    def _debug(self, value: object, summary: bool) -> None:
        if not isinstance(value, str):
            return
        text = value.lstrip()
        if summary:
            if text.rstrip() == "All checks passed!":
                self.debug_passed = True
            elif text.startswith("dbt was unable to connect to the specified database."):
                self.issues.pop(_SETUP_CONNECTION, None)
                self.issues[_classification(text) or _SETUP_CONNECTION] = None
            elif text.startswith(("Profile loading failed", "dbt looked for a profiles.yml file", "The profiles.yml")):
                self.issues[_classification(text) or _SETUP_PROFILE] = None
            elif text.startswith("Project loading failed"):
                self.issues[_classification(text) or _SETUP_PROJECT] = None
            elif text.startswith(("- git [ERROR", "Error from git --help:")):
                self.issues["Install Git or put it on PATH in the shell that starts datapug."] = None
        elif text.startswith("profiles.yml file [ERROR"):
            self.issues[_SETUP_PROFILE] = None
        elif text.startswith("dbt_project.yml file [ERROR"):
            self.issues[_SETUP_PROJECT] = None
        elif text.startswith("Connection test: [ERROR"):
            self.issues[_SETUP_CONNECTION] = None
        elif text == "Connection:":
            self._progress("Checking the target connection…")

    def failure(self) -> str:
        if self.verb == "deps":
            return "dbt deps failed. Check packages.yml / dependencies.yml, package versions, Git access and network connectivity."
        if self.issues and not self.conflict:
            return " ".join(self.issues)
        if not self.invocation or self.conflict:
            return ("dbt could not start with the required options. Check that the selected runtime has dbt Core "
                    "and the target adapter installed.")
        if self.verb == "debug":
            return "dbt debug failed. Check the project, target profile, adapter and database connection."
        return f"dbt {self.verb} failed. Check the project and target with dbt debug."


def _preview(value: object, limit: int) -> tuple[dict[str, Any], ...] | None:
    if not isinstance(value, str):
        return None
    try:
        rows = _json(value)
    except (ValueError, RecursionError):
        return None
    if not isinstance(rows, list) or len(rows) > limit:
        return None
    columns = None
    clean = []
    for row in rows:
        if not isinstance(row, dict) or len(row) > 1024:
            return None
        if columns is None:
            columns = list(row)
            if any(len(column) > 256 or not column.isprintable() for column in columns):
                return None
        if list(row) != columns:
            return None
        cells = {}
        for key, cell in row.items():
            if isinstance(cell, (list, dict)):
                try:
                    cell = json.dumps(cell, ensure_ascii=False, separators=(",", ":"))
                except (TypeError, ValueError, RecursionError):
                    return None
            if cell is not None and type(cell) not in {str, bool, int, float}:
                return None
            if type(cell) is float and not math.isfinite(cell):
                cell = str(cell)
            if isinstance(cell, str):
                # Make data visible without allowing terminal control sequences.
                raw_cell = cell
                cell = "".join(ch if ch.isprintable() else f"\\u{ord(ch):04x}" for ch in raw_cell[:_CELL_MAX])
                if len(cell) > _CELL_MAX or len(raw_cell) > _CELL_MAX:
                    cell = cell[:_CELL_MAX - 1] + "…"
            cells[key] = cell
        clean.append(cells)
    return tuple(clean)


def _invalid_json_constant(value: str) -> None:
    raise ValueError


def _unique_json_object(items: list[tuple[str, Any]]) -> dict:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError
    return obj


def _json(content: str | bytes | bytearray) -> Any:
    return json.loads(content, object_pairs_hook=_unique_json_object, parse_constant=_invalid_json_constant)


def _show_result(code: int, events: _Events) -> DbtRunResult:
    if code:
        return DbtRunResult(code, message=events.failure())
    if events.conflict or events.preview is None:
        return DbtRunResult(code, message="dbt returned no valid preview. Check that the runtime supports dbt show with JSON output.")
    return DbtRunResult(code, preview=events.preview, message=f"Preview returned {len(events.preview)} rows.",
                        preview_available=True)


async def _lines(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
    pending = bytearray()
    oversized = False
    while chunk := await stream.read(64 * 1024):
        start = 0
        while start < len(chunk):
            newline = chunk.find(b"\n", start)
            end = len(chunk) if newline < 0 else newline
            if not oversized:
                if len(pending) + end - start > _EVENT_LIMIT:
                    pending.clear()
                    oversized = True
                else:
                    pending.extend(chunk[start:end])
            if newline < 0:
                break
            if not oversized and pending:
                yield bytes(pending)
                pending.clear()
            oversized = False
            start = newline + 1


class _WindowsJob:
    """The parent owns this handle even if the dbt launcher has already exited."""

    api: Any
    handle: Any
    assigned: bool = False

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        import ctypes
        from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, args, result in (("CreateJobObjectW", (LPVOID, LPCWSTR), HANDLE),
                                   ("AssignProcessToJobObject", (HANDLE, HANDLE), BOOL),
                                   ("TerminateJobObject", (HANDLE, DWORD), BOOL)):
            func = getattr(self.api, name)
            func.argtypes, func.restype = args, result
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.assigned = False

    def assign(self, pid: int) -> None:
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        import _winapi
        import ctypes

        handle = _winapi.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
        try:
            if not self.api.AssignProcessToJobObject(self.handle, handle):
                raise ctypes.WinError(ctypes.get_last_error())
            self.assigned = True
        finally:
            _winapi.CloseHandle(handle)

    def terminate(self) -> None:
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        import ctypes

        if not self.api.TerminateJobObject(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if sys.platform != "win32":
            return
        import _winapi

        _winapi.CloseHandle(self.handle)


# A new Windows process can spawn children before its parent assigns it to a
# job. Start only this isolated gate; release it after assignment succeeds.
_WINDOWS_GATE = ("import subprocess,sys; sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL) "
                 "if sys.stdin.buffer.read(1) == b'x' else 1)")


def _stop_process_tree(process: asyncio.subprocess.Process, job: _WindowsJob | None) -> None:
    try:
        if job is None:
            if sys.platform != "win32":
                os.killpg(process.pid, signal.SIGKILL)  # The group may outlive its leader.
            elif process.returncode is None:
                process.kill()
        elif job.assigned:
            job.terminate()
        elif process.returncode is None:
            process.kill()  # The gate has never been released.
    except (ProcessLookupError, PermissionError, OSError):
        pass


async def _kill_and_reap(spawn: asyncio.Task[asyncio.subprocess.Process], job: _WindowsJob | None) -> None:
    try:
        process = await spawn
    except (OSError, ValueError, NotImplementedError):
        return  # Failed before a child existed.
    _stop_process_tree(process, job)
    try:
        if process.stdout:
            while await process.stdout.read(64 * 1024):
                pass  # Flush the pipe so wait() can complete after kill().
    finally:
        await process.wait()


def _check_execution_project(run: DbtRun) -> None:
    project = DbtFiles(run.root)
    if project.config_error or project.name != run.package:
        raise DbtError("The linked dbt project changed before launch. Open the project and try again.")
    if run.verb == "deps":
        if project.config_revision != run.project_revision or _deps_directory(project) != run.artifact_dir:
            raise DbtError("Package installation settings changed. Reopen dbt deps to review the destination.")
        _check_output_files(run.log_dir / "dbt.log")
    else:
        _check_state_inputs(run)
        if project.config_revision != run.project_revision:
            raise DbtError("dbt_project.yml changed before launch. Reopen dbt Run and review its target.")
        if run.target is not None:
            run.target.verify_profile()
        if run.singular_test:
            _check_test_file(project, run.model_path, run.source_revision)
    for path, revision in run.model_inputs:
        _check_source(project, path, revision)
    if (run.selector_revision is not None
            and project.read("selectors.yml", missing=True).revision != run.selector_revision):
        raise DbtError("The reviewed selectors.yml changed. Preview the selection again.")
    if run.project_inputs and dbt_project_inputs(project) != run.project_inputs:
        raise DbtError("The saved dbt project inputs changed. Review the files before validating again.")


async def _execute(run: DbtRun, args: tuple[str, ...], events: _Events) -> int:
    if run.dispatch_guard:
        run.dispatch_guard()
    await asyncio.to_thread(_check_execution_project, run)
    env = await asyncio.to_thread(run._env) if run.password_provider else run._env()
    if run.target is not None and events.verb in {"run", "build", "test", "compile"}:
        events.route = await asyncio.to_thread(postgres_route, run.target, env)
    if run.dispatch_guard:
        run.dispatch_guard()
    try:
        job = _WindowsJob() if os.name == "nt" else None
    except OSError:
        raise DbtError("Cannot create a process job for dbt Core.") from None
    argv = (*run.runtime.argv, *args)
    if job is not None:
        # A Windows venv python.exe may itself be a forwarding launcher. Gate
        # the base interpreter so no forwarding child escapes job assignment.
        argv = (getattr(sys, "_base_executable", sys.executable), "-I", "-S", "-c", _WINDOWS_GATE, *argv)
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, cwd=run.root, env=env, stdin=subprocess.PIPE if job else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=job is None,
    ))
    try:
        process = await asyncio.shield(spawn)
        if run.dispatch_guard:
            run.dispatch_guard()
        if job is not None:
            job.assign(process.pid)
            assert process.stdin is not None
            process.stdin.write(b"x")
            process.stdin.close()
        if process.stdout:
            # dbt owns its local logs; interpret allowlisted JSON events, never relay stdout.
            async for line in _lines(process.stdout):
                events.feed(line)
        return await process.wait()
    except BaseException as exc:
        cleanup = asyncio.create_task(_kill_and_reap(spawn, job))
        # A second cancel must not interrupt the kill/reap begun by the first.
        cancelled = isinstance(exc, asyncio.CancelledError)
        while True:
            try:
                await asyncio.shield(cleanup)
                break
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError from None
        if isinstance(exc, (OSError, ValueError, NotImplementedError)):
            raise DbtError("Could not launch or read dbt Core. Check the selected runtime and its permissions.") from None
        raise
    finally:
        if job is not None:
            job.close()


type _StatKey = tuple[int, int, int, int, int]
type _Stamp = tuple[int, int, int, int, int, str]
type _Artifact = tuple[_Stamp, dict | None] | None
_MANIFEST_SCHEMA = re.compile(r"https://schemas\.getdbt\.com/dbt/manifest/v[1-9][0-9]*\.json")
_RESULT_SCHEMA = re.compile(r"https://schemas\.getdbt\.com/dbt/run-results/v[1-9][0-9]*\.json")
_SOURCES_SCHEMA = re.compile(r"https://schemas\.getdbt\.com/dbt/sources/v[1-9][0-9]*\.json")
_STATUSES = {"success", "pass", "warn", "fail", "error", "runtime error", "skipped", "partial success", "no-op", "reused"}
_FRESHNESS_STATUSES = {"pass", "warn", "error", "runtime error"}


def _stat_key(info: os.stat_result) -> _StatKey:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class _OversizedArtifact(DbtError):
    pass


@overload
def _read_current(path: Path, *, parse: Literal[True]) -> tuple[_Stamp, dict[str, Any]] | None: ...


@overload
def _read_current(path: Path, *, parse: Literal[False] = False) -> tuple[_Stamp, None] | None: ...


@overload
def _read_current(path: Path, *, parse: bool) -> _Artifact: ...


def _read_current(path: Path, *, parse: bool = False) -> _Artifact:
    """Fingerprint the bytes read, rejecting non-regular or concurrently replaced files."""
    try:
        if any(_linked(part) for part in (path, *path.parents)):
            return None
        original = path.stat()
        if parse and stat.S_ISREG(original.st_mode) and original.st_size > _MAX_ARTIFACT:
            raise _OversizedArtifact(f"{path.name} exceeds the 32 MiB verified artifact limit. "
                                    "The file was not read; no report or compiled SQL was verified.")
        if not stat.S_ISREG(original.st_mode) or original.st_size > _MAX_ARTIFACT:
            return None
        key = _stat_key(original)
        digest = hashlib.sha256()
        content = bytearray() if parse else None
        with path.open("rb") as handle:
            # Windows can report a different ctime from a file handle. Compare
            # file identity here and the full path stat before/after the read.
            if _stat_key(os.fstat(handle.fileno()))[:4] != key[:4]:
                return None
            count = 0
            while chunk := handle.read(128 * 1024):
                count += len(chunk)
                if count > original.st_size:
                    return None
                digest.update(chunk)
                if content is not None:
                    content.extend(chunk)
        if count != original.st_size or not _unchanged(path, key):
            return None
        data = None if content is None else _json(content)
        if parse and not isinstance(data, dict):
            return None
        return (*key, digest.hexdigest()), data
    except _OversizedArtifact:
        raise
    except (OSError, ValueError, RecursionError):
        return None


def _unchanged(path: Path, key: tuple) -> bool:
    try:
        return not any(_linked(part) for part in (path, *path.parents)) and _stat_key(path.stat()) == key
    except (OSError, ValueError):
        return False


def _artifact_pair(directory: Path, *, parse: bool = False) -> tuple[_Artifact, ...]:
    paths = tuple(directory / name for name in _ARTIFACTS)
    files = [_read_current(path, parse=parse) for path in paths]
    return tuple(item if item is not None and _unchanged(path, item[0][:-1]) else None
                 for path, item in zip(paths, files, strict=True))


def _compile_inputs(run: DbtRun) -> tuple[_StatKey, ...]:
    # Profile paths may be intentionally external or linked; only stat them, never read credentials here.
    if run.target is None or not (run.model_path or run.model_inputs or run.verb in {"compile", "parse"}):
        return ()
    try:
        config = run.root / "dbt_project.yml"
        paths = ((*((run.root / path) for path, _ in run.model_inputs), config) if run.model_inputs else
                 (run.root / run.model_path, config) if run.model_path else (config,))
        if any(_linked(part) for part in (*paths, *paths[0].parents)):
            return ()
        inputs = [item.stat() for item in (*paths, run.target.profiles_dir / "profiles.yml")]
        return tuple(_stat_key(info) for info in inputs) if all(stat.S_ISREG(info.st_mode) for info in inputs) else ()
    except (OSError, ValueError):
        return ()


def dbt_artifact_revision(run: DbtRun) -> tuple:
    """Snapshot current artifact bytes and input file identities, or () if unavailable."""
    manifest, results = _artifact_pair(run.artifact_dir)
    inputs = _compile_inputs(run)
    revision = (manifest[0], results[0], inputs) if manifest is not None and results is not None and inputs else ()
    return revision if dbt_artifact_current(run, revision) else ()


def dbt_artifact_current(run: DbtRun, revision: tuple) -> bool:
    """Cheap periodic check for changed or unavailable artifacts/model/config/profile."""
    if len(revision) != 3 or not revision[2]:
        return False
    manifest, results, inputs = revision
    return (_compile_inputs(run) == inputs and
            _unchanged(run.artifact_dir / _ARTIFACTS[0], manifest[:-1]) and
            _unchanged(run.artifact_dir / _ARTIFACTS[1], results[:-1]))


@dataclass(frozen=True)
class _Before:
    artifacts: tuple[_Artifact, ...]
    inputs: tuple[_StatKey, ...] = ()
    sources: _Artifact = None



_ROUTES: OrderedDict[tuple, PostgresRoute] = OrderedDict()
_ROUTES_LOCK = Lock()


def invocation_route(target: DbtTarget, invocation: str, manifest_sha256: str, results_sha256: str) -> PostgresRoute | None:
    """Only live-session receipts for these exact verified artifact bytes can authorize a data read."""
    with _ROUTES_LOCK:
        return _ROUTES.get((target, invocation, manifest_sha256, results_sha256))

def _check_output_files(*paths: Path) -> None:
    try:
        for path in paths:
            if any(_linked(part) for part in (path, *path.parents)):
                raise DbtError("dbt output must use regular local files, not links.")
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise DbtError("dbt output must use regular local files, not links.")
    except OSError:
        raise DbtError("Cannot access the dbt output directory. Check its permissions.") from None


def _before_run(run: DbtRun) -> _Before:
    project = DbtFiles(run.root)
    inputs = _compile_inputs(run) if run.verb in {"compile", "parse"} or run.model_inputs else ()
    if (run.verb in {"compile", "parse"} or run.model_inputs) and not inputs:
        raise DbtError("Cannot verify the dbt inputs. Check the project and profile paths and permissions.")
    if run.model_path:
        _check_source(project, run.model_path, run.source_revision)
    if run.model_inputs or run.selector_revision is not None:
        _check_execution_project(run)
    _check_state(run.root, run.artifact_dir, str(run.state_path) if run.state_path else "", run.defer)
    _check_output_files(*(run.artifact_dir / name for name in _ARTIFACTS), run.artifact_dir / "sources.json", run.log_dir / "dbt.log")
    sources_before = _read_current(run.artifact_dir / "sources.json") if run.verb == "source-freshness" else None
    return _Before(_artifact_pair(run.artifact_dir), inputs, sources_before)


def _metadata(artifact: dict, schema: re.Pattern[str], invocation: str) -> dict:
    header = _object(artifact.get("metadata"))
    version = header.get("dbt_schema_version")
    if (header.get("invocation_id") != invocation or not isinstance(version, str) or not schema.fullmatch(version)):
        raise ValueError
    return header


def _run_result(run: DbtRun, before: _Before, code: int, events: _Events) -> DbtRunResult:
    result = DbtRunResult(code)
    failure = events.failure() if code else ""
    if run.verb == "compile" and code:
        return replace(result, message=failure)
    if not events.invocation or events.conflict:
        return replace(result, message=failure or "dbt did not identify this invocation; no results can be verified.")
    try:
        project = DbtFiles(run.root)
        first, second = _artifact_pair(run.artifact_dir, parse=True)
        if first is None or second is None:
            raise ValueError
        manifest_stamp, manifest = first
        results_stamp, results = second
        if (manifest is None or results is None
                or before.artifacts[0] and manifest_stamp[-1] == before.artifacts[0][0][-1]
                or before.artifacts[1] and results_stamp[-1] == before.artifacts[1][0][-1]):
            raise ValueError
        header = _metadata(manifest, _ARTIFACT_SCHEMA if run.project_compile else _MANIFEST_SCHEMA, events.invocation)
        _metadata(results, _RESULT_SCHEMA, events.invocation)
        target, args = run.target, _object(results.get("args"))
        profiles_dir = args.get("profiles_dir")
        if (target is None or header.get("project_name") != project.name
                or target.adapter and header.get("adapter_type") != target.adapter
                or args.get("profile") != target.profile or args.get("target") != target.name
                or not isinstance(profiles_dir, str)
                or os.path.normcase(str(Path(profiles_dir))) != os.path.normcase(str(target.profiles_dir))
                or args.get("which", run.verb) != run.verb):
            raise ValueError
        nodes = manifest.get("nodes")
        if not isinstance(nodes, dict):
            raise ValueError
        rows = _result_rows(results, manifest)
        if run.model_inputs:
            _check_execution_project(run)
            if (_compile_inputs(run) != before.inputs or not run.selected_ids or args.get("which") != run.verb
                    or args.get("select") != run.selector.split() or args.get("indirect_selection") != "empty"
                    or args.get("exclude") or args.get("selector") or rows.keys() - run.selected_ids):
                raise ValueError
            for uid in run.selected_ids:
                node = _lookup(manifest, uid)
                if not node or node.get("resource_type") != uid.partition(".")[0]:
                    raise ValueError
                if node["resource_type"] != "model":
                    if uid not in rows:
                        raise ValueError
                    continue
                if run.verb == "test":
                    if uid in rows:
                        raise ValueError
                    continue
                ephemeral = _object(node.get("config")).get("materialized") == "ephemeral"
                if not ephemeral and uid not in rows:
                    raise ValueError
                if run.verb == "compile" and (node.get("compiled") is not True or
                                              not isinstance(node.get("compiled_code"), str)):
                    raise ValueError
        if run.verb == "compile":
            if run.compile_report and (args.get("select") != run.selector.split() or
                                       tuple(args.get("exclude") or ()) != run.exclude or args.get("selector")):
                raise ValueError
            sql = _compiled_sql(run, project, nodes, rows) if run.model_path and not run.compile_report else ""
            revision = (manifest_stamp, results_stamp, before.inputs)
            if not dbt_artifact_current(run, revision):
                raise ValueError
            if run.project_compile:
                directory = run.artifact_dir.relative_to(run.root).as_posix()
                result = replace(result, nodes=_report(project, manifest, rows), artifact_revision=revision,
                                 message=f"Compiled project for target {target.name!r}. Refreshed {directory}/manifest.json and run_results.json.")
            elif run.model_inputs:
                result = replace(result, nodes=_report(project, manifest, rows), artifact_revision=revision,
                                 message="Compiled the exact selected models.")
            elif run.compile_report:
                report = _report(project, manifest, rows)
                message = "Compiled the selected nodes." if report else "dbt compile returned no node results. Check the selection."
                result = replace(result, nodes=report, artifact_revision=revision, message=message)
            else:
                result = replace(result, compiled_sql=sql, artifact_revision=revision, message="Compiled the saved model.")
        else:
            report = _report(project, manifest, rows, stamps=(manifest_stamp, results_stamp),
                             store_flag=args.get("store_failures") is True, route=events.route)
            if not report:
                message = failure or f"dbt {run.verb} returned no node results. Check the selection."
            elif code:
                # A failed test explains its own exit code. Keep independent command diagnostics.
                node_failed = any(node.status in {"fail", "error", "runtime error"} for node in report)
                message = failure if events.issues or not node_failed else ""
            else:
                message = f"dbt {run.verb} completed · {len(report):,} node result{'s' if len(report) != 1 else ''}."
            result = replace(result, nodes=report, message=message)
            if run.model_inputs:
                result = replace(result, artifact_revision=(manifest_stamp, results_stamp, before.inputs))
        # An external dbt invocation may have overwritten a file during report construction.
        if not all(_unchanged(run.artifact_dir / name, stamp[:-1])
                   for name, stamp in zip(_ARTIFACTS, (manifest_stamp, results_stamp), strict=True)):
            raise ValueError
        route = events.route if project.config_revision == run.project_revision else None
        if route is not None:
            with _ROUTES_LOCK:
                _ROUTES[target, events.invocation, manifest_stamp[-1], results_stamp[-1]] = route
                if len(_ROUTES) > 128:
                    _ROUTES.popitem(last=False)
        if run.verb in {"run", "test", "build", "seed", "snapshot"}:
            result = replace(result, invocation_id=events.invocation,
                             invocation_route=route if run.verb in {"test", "build"} else None)
        if events.error_details:
            result = replace(result, error_detail="\n\n".join(events.error_details)[:16384])
        return result
    except DbtError as exc:
        detail = "\n\n".join(events.error_details)[:16384] if events.error_details else ""
        return DbtRunResult(code, message=str(exc), error_detail=detail)
    except (ValueError, OSError, RecursionError):
        message = ("No fresh, matching artifacts for this project and target. Check the dbt log and compile again."
                   if run.verb == "compile" and not run.model_path else
                   "No fresh, matching dbt artifacts for the saved model. Check the project and compile it again."
                   if run.verb == "compile" else "No verified node results for this invocation. Check the dbt target and selection.")
        detail = "\n\n".join(events.error_details)[:16384] if events.error_details else ""
        return DbtRunResult(code, message=f"{failure} {message}" if failure else message, error_detail=detail)


def _freshness_reason(status: str) -> str:
    if status == "warn":
        return "Freshness warning threshold exceeded."
    if status == "error":
        return "Freshness error threshold exceeded."
    if status == "runtime error":
        return "Source freshness check could not run."
    return ""


def _source_freshness_result(run: DbtRun, before: _Before, code: int, events: _Events) -> DbtRunResult:
    failure = events.failure() if code else ""
    if not events.invocation or events.conflict:
        return DbtRunResult(code, message=failure or "dbt did not identify this invocation; no results can be verified.")
    try:
        project = DbtFiles(run.root)
        sources_path = run.artifact_dir / "sources.json"
        parsed = _read_current(sources_path, parse=True)
        if parsed is None:
            raise ValueError
        sources_stamp, payload = parsed
        if payload is None or (before.sources is not None and sources_stamp[-1] == before.sources[0][-1]):
            raise ValueError
        _metadata(payload, _SOURCES_SCHEMA, events.invocation)
        entries = payload.get("results")
        if not isinstance(entries, list):
            raise ValueError
        # Optional manifest enriches source YAML file paths and row anchors when present.
        manifest_entry = _read_current(run.artifact_dir / "manifest.json", parse=True)
        manifest = manifest_entry[1] if manifest_entry is not None else None
        nodes: list[DbtNodeResult] = []
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError
            uid = entry.get("unique_id")
            status = entry.get("status")
            if (not isinstance(uid, str) or not _NODE_ID.fullmatch(uid) or uid in seen
                    or not isinstance(status, str) or status not in _FRESHNESS_STATUSES):
                raise ValueError
            seen.add(uid)
            rel_path = ""
            row_anchor: int | None = None
            rev = ""
            if isinstance(manifest, dict):
                src = _object(manifest.get("sources")).get(uid)
                if isinstance(src, dict):
                    raw_path = src.get("original_file_path")
                    if isinstance(raw_path, str) and raw_path:
                        try:
                            rel_path = project.editable_path(raw_path.replace("\\", "/")).relative_to(project.root).as_posix()
                            source_doc = project.read(rel_path)
                            rev = source_doc.revision
                            try:
                                yaml_node = yaml.compose(source_doc.text, Loader=yaml.BaseLoader)
                            except (yaml.YAMLError, RecursionError):
                                yaml_node = None
                            if yaml_node is not None:
                                row_anchor = _node_anchor(yaml_node, manifest, src)
                        except DbtError:
                            rel_path = ""
            nodes.append(DbtNodeResult(
                unique_id=uid,
                status=status,
                reason=_freshness_reason(status),
                path=rel_path,
                row=row_anchor,
                source_revision=rev,
                execution_time=dbt_execution_time(entry.get("execution_time")),
            ))
        if not _unchanged(sources_path, sources_stamp[:-1]):
            raise ValueError
        report = tuple(nodes)
        if not report:
            msg = failure or "dbt source freshness returned no source results. Check source freshness configuration."
        elif code:
            msg = failure or f"dbt source freshness failed · {len(report):,} source result{'s' if len(report) != 1 else ''}."
        else:
            msg = f"dbt source freshness completed · {len(report):,} source result{'s' if len(report) != 1 else ''}."
        return DbtRunResult(code, nodes=report, message=msg, invocation_id=events.invocation)
    except DbtError as exc:
        return DbtRunResult(code, message=str(exc))
    except (ValueError, OSError, RecursionError):
        msg = "No verified source freshness results for this invocation. Check sources.yml freshness config and target."
        return DbtRunResult(code, message=f"{failure} {msg}" if failure else msg)


def _run_operation_result(run: DbtRun, before: _Before, code: int, events: _Events) -> DbtRunResult:
    failure = events.failure() if code else ""
    if not events.invocation or events.conflict:
        return DbtRunResult(code, message=failure or "dbt did not identify this invocation; no results can be verified.")
    if code:
        return DbtRunResult(code, message=failure or "dbt run-operation failed. Check the macro name, arguments, and target.",
                            invocation_id=events.invocation)
    return DbtRunResult(0, message="dbt run-operation completed.", invocation_id=events.invocation)


def _lookup(manifest: dict, key: str) -> dict:
    for collection in ("nodes", "sources", "unit_tests"):
        node = _object(manifest.get(collection)).get(key)
        if isinstance(node, dict) and node.get("unique_id") == key:
            return node
    return {}


def _result_rows(results: dict, manifest: dict) -> dict[str, dict]:
    rows = results.get("results")
    if not isinstance(rows, list):
        raise ValueError
    indexed = {}
    for row in rows:
        row = _object(row)
        key, status, failures = row.get("unique_id"), row.get("status"), row.get("failures")
        if (not isinstance(key, str) or not _NODE_ID.fullmatch(key) or key in indexed
                or not isinstance(status, str) or status not in _STATUSES or not _lookup(manifest, key)
                or failures is not None and (type(failures) is not int or not 0 <= failures < 2**63)):
            raise ValueError
        indexed[key] = row
    return indexed


def _original_path(node: dict) -> str:
    path = node.get("original_file_path")
    if not isinstance(path, str) or not path or not path.isprintable():
        return ""
    cleaned = path.replace("\\", "/")
    if cleaned.startswith("/") or ":" in cleaned:
        return cleaned
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part == ".." for part in parts):
        return cleaned
    return "/".join(parts)


def _compiled_sql(run: DbtRun, project: DbtFiles, nodes: dict, rows: dict[str, dict]) -> str:
    document = _check_source(project, run.model_path, run.source_revision)
    matches = []
    folded_matches = []
    norm_model_path = os.path.normcase(run.model_path)
    for key, row in rows.items():
        node = _object(nodes.get(key))
        if (row["status"] == "success" and node.get("resource_type") == "model"
                and node.get("package_name") == project.name):
            orig = _original_path(node)
            if orig == run.model_path:
                matches.append((node, row))
            elif os.name == "nt" and os.path.normcase(orig) == norm_model_path:
                folded_matches.append((node, row))
    if not matches and os.name == "nt":
        matches = folded_matches
    if len(matches) != 1:
        raise ValueError
    node, row = matches[0]
    raw = node.get("raw_code")
    compiled = node.get("compiled_code")
    if (node.get("compiled") is not True or not isinstance(raw, str)
            or DbtProject._artifact_input(raw) != DbtProject._artifact_input(document.text)
            or not isinstance(compiled, str) or not compiled.strip()
            or "compiled_code" in row and row["compiled_code"] != compiled
            or len(compiled) > 2 * 1024 * 1024
            or not all(ch.isprintable() or ch in "\n\r\t" for ch in compiled)):
        raise ValueError
    return compiled


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_MAX_DETAIL_CHARS = 16384
_MAX_TEST_SQL_CHARS = 262144


def _clean_detail(raw: object, *, limit: int = _MAX_DETAIL_CHARS) -> str:
    if not isinstance(raw, str):
        return ""
    stripped = _ANSI_ESCAPE.sub("", raw).strip()
    if not stripped:
        return ""
    text = "".join(ch if (ch in "\r\n\t" or (ch.isprintable() and ord(ch) >= 32)) else " " for ch in stripped[:limit])
    return text.strip()


def _clean_sql(raw: object, *, limit: int = _MAX_TEST_SQL_CHARS) -> str:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > limit:
        return ""
    if not all(ch.isprintable() or ch in "\n\r\t" for ch in raw):
        return ""
    return raw


def _read_confined_sql(root: Path, rel_path: object) -> str:
    if not isinstance(rel_path, str) or not rel_path.strip():
        return ""
    normalized = rel_path.replace("\\", "/").lstrip("./")
    parts = PurePosixPath(normalized).parts
    if not parts or any(part in {"", ".", ".."} for part in parts) or ":" in normalized or normalized.startswith("/"):
        return ""
    try:
        resolved_root = root.resolve(strict=True)
        candidate = resolved_root.joinpath(*parts)
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
            return ""
        if resolved.stat().st_size > _MAX_TEST_SQL_CHARS:
            return ""
        return _clean_sql(resolved.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return ""


def _test_compiled_sql(root: Path, node: dict, row: dict, evidence: FailureEvidence | None) -> str:
    if evidence is not None and evidence.sql:
        return evidence.sql
    for candidate in (row.get("compiled_code"), node.get("compiled_code")):
        sql = _clean_sql(candidate)
        if sql:
            return sql
    for path_key in ("compiled_path", "build_path"):
        sql = _read_confined_sql(root, node.get(path_key))
        if sql:
            return sql
    return ""


def read_run_artifact_details(project_dir: str, artifact_dir: str, invocation_id: str, node_id: str) -> tuple[str, str]:
    """Read invocation-matched (compiled_sql, error_detail) for one node from local dbt artifacts."""
    if not project_dir or not invocation_id or not node_id or not _INVOCATION_ID.fullmatch(invocation_id):
        return "", ""
    try:
        root = Path(project_dir).resolve(strict=True)
    except OSError:
        return "", ""
    art_rel = (artifact_dir or "target").replace("\\", "/").lstrip("./")
    parts = PurePosixPath(art_rel).parts
    if not parts or any(part in {"", ".", ".."} for part in parts) or ":" in art_rel or art_rel.startswith("/"):
        return "", ""
    try:
        art_path = root.joinpath(*parts).resolve(strict=True)
        if not art_path.is_relative_to(root) or not art_path.is_dir():
            return "", ""
    except OSError:
        return "", ""
    results_loaded = _read_current(art_path / "run_results.json", parse=True)
    if results_loaded is None or not isinstance(results_loaded[1], dict):
        return "", ""
    results_doc = results_loaded[1]
    res_meta = _object(results_doc.get("metadata"))
    if res_meta.get("invocation_id") != invocation_id:
        return "", ""
    matched_row: dict | None = None
    raw_results = results_doc.get("results")
    if isinstance(raw_results, list):
        for entry in raw_results:
            if isinstance(entry, dict) and entry.get("unique_id") == node_id:
                matched_row = entry
                break
    if matched_row is None:
        return "", ""
    error_detail = _clean_detail(matched_row.get("message"))
    manifest_node: dict = {}
    manifest_loaded = _read_current(art_path / "manifest.json", parse=True)
    if manifest_loaded is not None and isinstance(manifest_loaded[1], dict):
        m_doc = manifest_loaded[1]
        if _object(m_doc.get("metadata")).get("invocation_id") == invocation_id:
            manifest_node = _lookup(m_doc, node_id)
    compiled_sql = _test_compiled_sql(root, manifest_node, matched_row, None)
    return compiled_sql, error_detail


def _node_reason(row: dict) -> str:
    status, failures = row["status"], row.get("failures")
    if status in {"fail", "warn"}:
        if failures is not None:
            return f"{failures:,} failure{'s' if failures != 1 else ''} reported. Review the test definition and affected data."
        return "Review the test definition and its configured failure thresholds."
    if status in {"error", "runtime error"}:
        return _classification(row.get("message")) or "Check the node and its dependencies; use dbt debug to verify the target."
    if status == "skipped":
        return "Not executed. Check upstream failures and the selection."
    if status == "partial success":
        return "Only part of the node succeeded. Review the node and its dependencies before rerunning."
    return ""


def _report(project: DbtFiles, manifest: dict, rows: dict[str, dict], *, stamps: tuple = (),
            store_flag: bool = False, route: PostgresRoute | None = None) -> tuple[DbtNodeResult, ...]:
    # Keep only digests and parsed YAML, not every model's SQL, for this invocation.
    check_sql = bool(stamps) and any(row["status"] in {"warn", "fail", "error", "runtime error"} for row in rows.values())

    @cache
    def source(file: str) -> tuple[str, bytes, yaml.Node | None]:
        suffix = Path(file).suffix.lower()
        if suffix not in {".sql", ".yml", ".yaml", ".py", ".csv"}:
            return "", b"", None
        try:
            doc = project.read(file)
        except (DbtError, OSError, ValueError):
            return "", b"", None
        if suffix in {".py", ".csv"}:
            return doc.revision, b"", None
        if suffix == ".sql":
            digest = hashlib.sha256(DbtProject._artifact_input(doc.text).encode()).digest() if check_sql else b""
            return doc.revision, digest, None
        try:
            document = yaml.compose(doc.text, Loader=yaml.BaseLoader)
        except (yaml.YAMLError, RecursionError):
            document = None
        return doc.revision, b"", document

    def matching_sql_revision(path: str, raw: object) -> str:
        if isinstance(raw, str):
            revision, digest, _ = source(path)
            if digest and hashlib.sha256(DbtProject._artifact_input(raw).encode("utf-8", "surrogatepass")).digest() == digest:
                return revision
        return ""

    models = {}
    report = []
    for number, (key, row) in enumerate(rows.items(), 1):
        node = _lookup(manifest, key)
        path = _original_path(node) if node.get("package_name") == project.name else ""
        source_revision, _, document = source(path) if path else ("", b"", None)
        if not source_revision:
            path = ""
        anchor = _node_anchor(document, manifest, node) if document is not None else None
        evidence = failure_evidence(project, manifest, rows, node, row, path, stamps, store_flag, models,
                                    source_revision, matching_sql_revision, number, route)
        revision = ""
        kind = node.get("resource_type")
        if stamps and kind in {"test", "unit_test"} and key.startswith(kind + "."):
            definition = {k: node[k] for k in ("unique_id", "raw_code", "checksum", "test_metadata", "config", "given",
                                                "expect", "overrides", "depends_on", "model", "versions") if k in node}
            revision = hashlib.sha256(json.dumps(definition, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        affected, elapsed = _node_metrics(row)
        raw_error = _clean_detail(row.get("message")) if row["status"] in {"fail", "warn", "error", "runtime error"} else ""
        test_sql = (_test_compiled_sql(project.root, node, row, evidence)
                    if kind in {"test", "unit_test"} or key.startswith(("test.", "unit_test.")) else "")
        report.append(DbtNodeResult(key, row["status"], _node_reason(row), path, anchor, evidence, revision,
                                    source_revision, rows_affected=affected, execution_time=elapsed,
                                    error_detail=raw_error, compiled_sql=test_sql))
    return tuple(report)


def _node_anchor(document: yaml.Node, manifest: dict, node: dict) -> int | None:
    if node.get("resource_type") == "unit_test":
        from datapug.dbt_unit_tests import unit_test_anchor
        return unit_test_anchor(document, node.get("model"), node.get("name"))
    if node.get("resource_type") == "test":
        return _test_anchor(document, manifest, node)
    return None


def _yaml_key(node: yaml.Node | None, key: str) -> yaml.Node | None:
    if isinstance(node, yaml.MappingNode):
        matches = [value for name, value in node.value if isinstance(name, yaml.ScalarNode) and name.value == key]
        if len(matches) == 1:
            return matches[0]
    return None


def _scalar(node: yaml.Node | None) -> str | None:
    return node.value if isinstance(node, yaml.ScalarNode) else None


def _named_item(sequence: yaml.Node | None, name: object) -> yaml.Node | None:
    if isinstance(sequence, yaml.SequenceNode) and isinstance(name, str):
        matches = [item for item in sequence.value if _scalar(_yaml_key(item, "name")) == name]
        if len(matches) == 1:
            return matches[0]
    return None


def _test_anchor(document: yaml.Node | None, manifest: dict, test: dict) -> int | None:
    meta = _object(test.get("test_metadata"))
    name, namespace, attached = meta.get("name"), meta.get("namespace"), test.get("attached_node")
    if not isinstance(name, str) or namespace is not None and not isinstance(namespace, str) or not isinstance(attached, str):
        return None
    node = _lookup(manifest, attached)
    if node.get("package_name") != test.get("package_name"):
        return None
    group = {"model": "models", "seed": "seeds", "snapshot": "snapshots"}.get(attached.split(".", 1)[0])
    if group:
        owner = _named_item(_yaml_key(document, group), node.get("name"))
        if _yaml_key(owner, "versions") is not None:
            return None  # Versioned tests may be inherited or overridden; open the file only.
    elif attached.startswith("source."):
        source = _named_item(_yaml_key(document, "sources"), node.get("source_name"))
        owner = _named_item(_yaml_key(source, "tables"), node.get("name"))
    else:
        return None
    if column := test.get("column_name"):
        owner = _named_item(_yaml_key(owner, "columns"), column)
    if owner is None:
        return None
    spelling = f"{namespace}.{name}" if namespace else name
    matches: list[tuple[int, int]] = []
    for property_name in ("tests", "data_tests"):
        tests = _yaml_key(owner, property_name)
        if not isinstance(tests, yaml.SequenceNode):
            continue
        for item in tests.value:
            if _scalar(item) == spelling or (isinstance(item, yaml.MappingNode) and len(item.value) == 1
                                             and _scalar(item.value[0][0]) == spelling):
                matches.append((item.start_mark.index, item.start_mark.line))
    # Aliases point to their definition's marks, not necessarily to this owner.
    if len(matches) == 1 and owner.start_mark.index <= matches[0][0] < owner.end_mark.index:
        return matches[0][1]
    return None


def dbt_project_inputs(project: DbtFiles) -> tuple:
    """Bounded inventory, including additions and removals, without retaining project text."""
    inputs = [(path, _stat_key(project._path(path).stat())) for path in project.paths()]
    # Installed package macros/models are executable project inputs too, not output artifacts.
    value = project.config.get("packages-install-path", "dbt_packages")
    if not _literal(value):
        raise DbtError("Validation requires a literal, confined packages-install-path.")
    packages = project._path(value)
    if packages == project.root:
        raise DbtError("Validation requires a separate package directory.")
    if packages.exists():
        for directory, folders, files in packages.walk(follow_symlinks=False):
            folders[:] = sorted(name for name in folders if name != ".git")
            for name in (*folders, *sorted(files)):
                path = directory / name
                if _linked(path):
                    raise DbtError("Validation cannot bind linked package inputs. Install confined package files.")
                inputs.append((path.relative_to(project.root).as_posix(), _stat_key(path.stat())))
                if len(inputs) > 20_000:
                    raise DbtError("The validation input inventory exceeds 20,000 entries.")
    return tuple(inputs)


def prepare_dbt_models(home: str, model_paths: tuple[str, ...], settings: DbtTargetSettings, *,
                       runtime_path: str = "") -> DbtRun:
    """Prepare a parse bound to saved models in configured roots; never accept selection syntax."""
    if (not isinstance(model_paths, tuple) or not 1 <= len(model_paths) <= 128
            or any(not isinstance(path, str) for path in model_paths) or len(set(model_paths)) != len(model_paths)):
        raise DbtError("Choose between 1 and 128 distinct saved dbt model paths.")
    run = prepare_dbt_run(home, "", "", settings, "parse", runtime_path=runtime_path)
    project = DbtFiles(run.root)
    available = set(project.models())
    inputs = []
    for path in model_paths:
        if path not in available or Path(path).as_posix() != path or not _selector_literal(path):
            raise DbtError("Choose exact saved model paths under the project's configured model-paths.")
        inputs.append((path, project.read(path).revision))
    return replace(run, model_inputs=tuple(inputs), project_inputs=dbt_project_inputs(project))


def _parse_result(run: DbtRun, before: _Before, code: int, events: _Events) -> DbtRunResult:
    if code or not events.invocation or events.conflict:
        return DbtRunResult(code, message=events.failure())
    try:
        _check_execution_project(run)
        artifact = _read_current(run.artifact_dir / "manifest.json", parse=True)
        if artifact is None or artifact[1] is None:
            raise ValueError
        stamp, manifest = artifact
        header = _metadata(manifest, _MANIFEST_SCHEMA, events.invocation)
        if (before.artifacts[0] and stamp[-1] == before.artifacts[0][0][-1]
                or header.get("project_name") != run.package or run.target is None
                or header.get("adapter_type") != run.target.adapter
                or not isinstance(manifest.get("nodes"), dict)
                or _compile_inputs(run) != before.inputs
                or not _unchanged(run.artifact_dir / "manifest.json", stamp[:-1])):
            raise ValueError
        return DbtRunResult(code, message="Parsed saved project; fresh manifest verified.",
                            manifest_revision=(stamp, before.inputs), invocation_id=events.invocation)
    except (DbtError, ValueError, OSError, RecursionError):
        return DbtRunResult(code, message="No fresh, matching parse manifest for the saved project and target.")


def select_dbt_models(run: DbtRun, parsed: DbtRunResult, *, downstream: bool = False,
                      command: str = "compile") -> DbtRun:
    """Resolve exact saved models and, for test/build, their tests from the verified preflight."""
    if run.verb != "parse" or not run.model_inputs:
        raise DbtError("Scoped hooks require a parse bound to saved models.")
    if command not in POST_AI_HOOKS or downstream and command != "compile":
        raise DbtError("Choose a scoped dbt hook; only compile can include downstream models.")
    try:
        _check_execution_project(run)
        artifact = _read_current(run.artifact_dir / "manifest.json", parse=True)
        if (not parsed.manifest_revision or artifact is None or artifact[1] is None
                or artifact[0] != parsed.manifest_revision[0]
                or _compile_inputs(run) != parsed.manifest_revision[1]):
            raise ValueError
        manifest = artifact[1]
        project = DbtFiles(run.root)
        nodes = manifest["nodes"]
        if not isinstance(nodes, dict) or any(not isinstance(node, dict) for node in nodes.values()):
            raise ValueError
        selected: dict[str, None] = {}
        for path, revision in run.model_inputs:
            matches = [uid for uid, node in nodes.items() if node.get("package_name") == run.package
                       and node.get("resource_type") == "model" and _original_path(node) == path]
            if not matches and os.name == "nt":
                norm_path = os.path.normcase(path)
                matches = [uid for uid, node in nodes.items() if node.get("package_name") == run.package
                           and node.get("resource_type") == "model"
                           and os.path.normcase(_original_path(node)) == norm_path]
            if len(matches) != 1:
                if not matches and _disabled_matches(manifest, run.package, path, "model"):
                    raise DbtError(f"Cannot run scoped hook for {path}: the model is disabled in dbt's manifest; nothing was executed.")
                if not matches and _dbt_ignored(run.root, path):
                    raise DbtError(f"Cannot run scoped hook for {path}: the model is excluded by .dbtignore; nothing was executed.")
                raise ValueError
            node = nodes[matches[0]]
            raw = node.get("raw_code")
            if (not isinstance(raw, str)
                    or DbtProject._artifact_input(raw) != DbtProject._artifact_input(project.read(path).text)):
                raise ValueError
            selected[matches[0]] = None
        if downstream:
            pending = list(selected)
            visited = set(pending)
            graph = manifest.get("child_map")
            if not isinstance(graph, dict) or any(uid not in graph or not isinstance(graph[uid], list) for uid in pending):
                raise ValueError
            while pending:
                current = pending.pop()
                if current not in graph:
                    continue
                children = graph[current]
                if not isinstance(children, list):
                    raise ValueError
                for uid in children:
                    if isinstance(uid, str) and uid not in visited:
                        visited.add(uid)
                        pending.append(uid)
                        if nodes.get(uid, {}).get("resource_type") == "model":
                            selected[uid] = None
        # Select tests explicitly. Core otherwise expands each part of an intersection
        # independently, which is not equivalent to taking the tests of the final model set.
        unit_tests = manifest.get("unit_tests", {}) if command in {"test", "build"} else {}
        if not isinstance(unit_tests, dict):
            raise ValueError
        if command in {"test", "build"}:
            model_ids = frozenset(selected)
            for uid, node in chain(nodes.items(), unit_tests.items()):
                if node["resource_type"] in {"test", "unit_test"}:
                    parents = node["depends_on"]["nodes"]
                    if not isinstance(parents, list):
                        raise ValueError
                    if not model_ids.isdisjoint(parents):
                        selected[uid] = None
        kinds = {"model", "test", "unit_test"} if command in {"test", "build"} else {"model"}
        fqns: Counter[tuple[str, str, str]] = Counter()
        prefixes: set[tuple[str, str, str]] = set()
        for node in chain(nodes.values(), unit_tests.values()):
            fqn, package, kind = node.get("fqn"), node.get("package_name"), node.get("resource_type")
            if (kind in kinds and isinstance(package, str)
                    and isinstance(fqn, list) and all(isinstance(part, str) for part in fqn)):
                name = ".".join(fqn)
                fqns[kind, package, name] += 1
                pieces = name.split(".")
                prefixes.update((kind, package, ".".join(pieces[:end])) for end in range(1, len(pieces)))
                # Core also tries the FQN without the package, and matches literal leaves.
                # Either can alias a different full FQN in the same schema file.
                if len(fqn) > 1:
                    unscoped = ".".join(fqn[1:]).split(".")
                    prefixes.add((kind, package, fqn[-1]))
                    prefixes.update((kind, package, ".".join(unscoped[:end])) for end in range(1, len(unscoped) + 1))
        selectors = []
        for uid in selected:
            node = _lookup(manifest, uid)
            kind = node.get("resource_type")
            if kind not in kinds or not _NODE_ID.fullmatch(uid) or not uid.startswith(kind + "."):
                raise ValueError
            # Full FQN plus package intersection avoids filesystem globbing into dependencies.
            fqn, package = node.get("fqn"), node.get("package_name")
            if (not isinstance(fqn, list) or not fqn or not isinstance(package, str)
                    or not _SELECTOR_NAME.fullmatch(package)
                    or any(not isinstance(part, str) or not _SELECTOR_NAME.fullmatch(part) for part in fqn)):
                raise ValueError
            name = ".".join(fqn)
            if fqns[kind, package, name] != 1 or (kind, package, name) in prefixes:
                raise ValueError
            criterion = ""
            if package == run.package:
                path = _original_path(node)
                if not _selector_literal(path):
                    raise ValueError
                criterion = f"path:{path},"
            selectors.append(f"package:{package},{criterion}fqn:{name},resource_type:{kind}")
        return replace(run, verb=command, selector=" ".join(selectors), selected_ids=tuple(selected))
    except DbtError:
        raise
    except (KeyError, TypeError, ValueError):
        raise DbtError("Cannot identify every exact model in the fresh parse manifest; nothing was executed.") from None


_INCREMENTAL_CONFIG_RE = re.compile(
    r"""materialized\s*=\s*['"]incremental['"]""",
    re.IGNORECASE,
)


def _is_incremental_resource(index: Any, resource: Any) -> bool:
    """Offline check whether an indexed model declares materialized='incremental'."""
    if getattr(resource, "kind", "") != "model":
        return False
    materialized = str(getattr(resource, "materialized", "") or "").strip().lower()
    if materialized == "incremental":
        return True
    path = getattr(resource, "path", "")
    if path and path.lower().endswith(".sql"):
        try:
            text = index.read(path)
        except Exception:
            text = ""
        if text and _INCREMENTAL_CONFIG_RE.search(text):
            return True
    return False


def full_refresh_incremental_blast_radius(
    index: Any,
    *,
    select: str = "",
    model_path: str = "",
    include_upstream: bool = False,
) -> tuple[str, ...]:
    """Identify incremental models (especially upstream ancestors) caught in a ``--full-refresh`` selection."""
    if index is None:
        return ()
    resources = getattr(index, "resources", None)
    if not resources:
        return ()
    caught: list[str] = []
    seen: set[str] = set()

    def _record_ancestors(target_key: str, *, include_self: bool = False) -> None:
        if include_self and target_key in resources:
            res = resources[target_key]
            if _is_incremental_resource(index, res) and res.name not in seen:
                seen.add(res.name)
                caught.append(res.name)
        for dep in index.dependencies(target_key, direction="upstream", transitive=True):
            if _is_incremental_resource(index, dep) and dep.name not in seen:
                seen.add(dep.name)
                caught.append(dep.name)

    if model_path and include_upstream:
        norm = model_path.replace("\\", "/").lstrip("./")
        for key, res in resources.items():
            if res.kind == "model" and res.path == norm:
                _record_ancestors(key)

    for raw_token in select.split():
        token = raw_token.strip()
        if not token:
            continue
        has_up = token.startswith("+") or token.startswith("@") or bool(re.match(r"^\d+\+", token))
        has_down = token.endswith("+") or token.startswith("@") or bool(re.search(r"\+\d+$", token))
        if not has_up and not include_upstream:
            continue
        core = re.sub(r"^(?:@|\d*\+)", "", token)
        core = re.sub(r"\+\d*$", "", core)
        core = core.removeprefix("path:")
        for key, res in resources.items():
            if res.kind != "model":
                continue
            if res.name == core or res.path == core or key == core:
                _record_ancestors(key, include_self=has_down and has_up)

    return tuple(caught)
