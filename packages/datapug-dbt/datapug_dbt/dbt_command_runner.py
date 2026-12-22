"""dbt-specific runtime resolution and destination guards for DataPug's Command Runner."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import os
from pathlib import Path
import re
import sys

from datapug.command_runner import (
    CommandRunnerError,
    CommandSpec,
    ResolvedCommandContext,
    _get_env_path,
    _merged_env,
    build_command_env,
)
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_profiles import DbtTarget, DbtTargetSettings, _env_lookup
from datapug_dbt.dbt_run import _dbt_in, discover_dbt_project, find_dbt_runtime
from datapug.process import _environment_of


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

    options: dict[str, str] = {}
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
