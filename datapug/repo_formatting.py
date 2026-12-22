"""Read-only auto-detection of repo SQL formatter configs (.sqlfluff, sqlfmt, pre-commit).

Parses bounded local configuration files without executing subprocesses, derives a
matched DataPug FormattingProfile + RepoStyleHints for instant offline editing and
IntelliSense, discovers installed native CLIs, and computes deterministic SHA-256
trust fingerprints tied to the exact config bytes and executable path.
"""
from __future__ import annotations

import configparser
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import tomllib
from typing import Any, Literal

import pathspec
import yaml

from datapug.fs import ProjectError as DbtError, _linked, _safe_root
from datapug.process import is_native_executable as _native_dbt
from datapug.formatting import DEFAULT_FORMATTING, FormattingProfile

RepoFormatterMode = Literal["auto", "sqlfmt", "sqlfluff", "native"]
ResolvedFormatterTool = Literal["sqlfmt", "sqlfluff", "native"]

REPO_FORMATTER_MODES: tuple[tuple[str, RepoFormatterMode], ...] = (
    ("Auto (follow repo config)", "auto"),
    ("Prefer sqlfmt", "sqlfmt"),
    ("Prefer SQLFluff", "sqlfluff"),
    ("Built-in DataPug only", "native"),
)
REPO_FORMATTER_MODE_KEYS = frozenset(key for _, key in REPO_FORMATTER_MODES)
TOOL_LABELS: dict[str, str] = {"sqlfluff": "SQLFluff", "sqlfmt": "sqlfmt", "pg_format": "pgFormatter"}
REPO_FORMAT_CONFIG_NAMES = frozenset({
    ".sqlfluff",
    ".sqlfluffignore",
    "pyproject.toml",
    ".pre-commit-config.yaml",
    "setup.cfg",
    "tox.ini",
    "pep8.ini",
})

_MAX_CONFIG_BYTES = 128 * 1024
_MAX_ANCESTORS = 64
_MAX_PRECOMMIT_HOOKS = 128
_LEGACY_INI_FILES = ("setup.cfg", "tox.ini", "pep8.ini")
_RULE_SPLIT = re.compile(r"[\s,]+")


@dataclass(frozen=True, slots=True)
class RepoStyleHints:
    """Additional style signals beyond FormattingProfile (completion, AI, UI)."""

    function_case: str = "preserve"   # "preserve" | "lower" | "upper"
    literal_case: str = "preserve"    # "preserve" | "lower" | "upper"
    line_length: int | None = None
    dialect: str = ""
    templater: str = ""               # sqlfluff: dbt | jinja | raw | placeholder | ""
    sqlfmt_exclude: tuple[tuple[Path, str], ...] = ()
    rules_summary: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PreCommitFormatHook:
    tool: Literal["sqlfmt", "sqlfluff"]
    hook_id: str
    fixes: bool
    args: tuple[str, ...] = ()
    source: Path | None = None


@dataclass(frozen=True, slots=True)
class RepoFormatConfig:
    tool: ResolvedFormatterTool
    mode: RepoFormatterMode
    detected_tools: tuple[str, ...]
    root: Path
    project_root: Path
    config_files: tuple[Path, ...]
    control_files: tuple[Path, ...]
    profile: FormattingProfile
    hints: RepoStyleHints
    executable: Path | None
    executable_source: str
    trust_fingerprint: str
    config_digest: str
    summary: str
    pre_commit_hooks: tuple[PreCommitFormatHook, ...] = ()
    warnings: tuple[str, ...] = ()
    uses_dbt_templater: bool = False

    @property
    def is_repo_managed(self) -> bool:
        return self.tool in {"sqlfmt", "sqlfluff"}

    @property
    def idle_autosave_eligible(self) -> bool:
        """True only when external CLI formatting is safe to trigger after an idle pause.

        SQLFluff with the dbt templater can invoke dbt Core, project macros, or
        warehouse connections and must never run on a typing/idle timer.
        """
        if self.tool == "sqlfmt":
            return self.executable is not None
        if self.tool == "sqlfluff":
            return self.executable is not None and not self.uses_dbt_templater
        return False


def native_repo_format_config(
    project_root: Path,
    profile: FormattingProfile,
    *,
    mode: RepoFormatterMode = "auto",
) -> RepoFormatConfig:
    """Fallback sentinel when no repo formatter config applies."""
    return RepoFormatConfig(
        tool="native",
        mode=mode,
        detected_tools=(),
        root=project_root,
        project_root=project_root,
        config_files=(),
        control_files=(),
        profile=profile,
        hints=RepoStyleHints(),
        executable=None,
        executable_source="",
        trust_fingerprint="",
        config_digest="",
        summary="Built-in DataPug formatter",
    )


def enclosing_repo_root(project_root: Path) -> Path:
    """Find the enclosing Git repository root without traversing symlinks."""
    try:
        current = _safe_root(project_root)
    except (DbtError, OSError, ValueError):
        return project_root
    candidate = current
    for _ in range(_MAX_ANCESTORS):
        git_marker = candidate / ".git"
        try:
            if not _linked(git_marker) and (git_marker.is_dir() or git_marker.is_file()):
                return candidate
        except OSError:
            pass
        parent = candidate.parent
        if parent == candidate:
            break
        if _linked(parent):
            break
        candidate = parent
    return current


def _read_config_bytes(path: Path) -> bytes | None:
    try:
        if _linked(path):
            return None
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CONFIG_BYTES:
            return None
        with path.open("rb") as handle:
            data = handle.read(_MAX_CONFIG_BYTES + 1)
        return None if len(data) > _MAX_CONFIG_BYTES else data
    except OSError:
        return None


def _ancestor_dirs(root: Path, project_root: Path, file_path: str = "") -> tuple[Path, ...]:
    """Return outermost-to-innermost directories from config root down to file parent."""
    dirs: list[Path] = []
    if project_root.is_relative_to(root):
        rel = project_root.relative_to(root)
        cur = root
        dirs.append(cur)
        for part in rel.parts:
            cur = cur / part
            if _linked(cur):
                return (project_root,)
            dirs.append(cur)
    else:
        dirs.append(project_root)

    if file_path:
        norm = file_path.replace("\\", "/").strip("/")
        rel_file = Path(norm)
        if not rel_file.is_absolute() and ".." not in rel_file.parts:
            cur = project_root
            for part in rel_file.parent.parts:
                if not part or part == ".":
                    continue
                cur = cur / part
                try:
                    if _linked(cur) or not cur.is_dir():
                        break
                except OSError:
                    break
                if cur not in dirs:
                    dirs.append(cur)
    return tuple(dirs)


def _flag_value(args: tuple[str, ...], names: tuple[str, ...]) -> str | None:
    for i, token in enumerate(args):
        for name in names:
            if token == name and i + 1 < len(args):
                return args[i + 1]
            if name.startswith("--") and token.startswith(name + "="):
                return token.split("=", 1)[1]
    return None


def _entry_basename(entry: str) -> str:
    tokens = entry.strip().split()
    if not tokens:
        return ""
    first = tokens[0].strip("'\"")
    return Path(first).name.lower()


def _parse_pre_commit(path: Path, data: bytes) -> tuple[list[PreCommitFormatHook], list[str]]:
    hooks: list[PreCommitFormatHook] = []
    warnings: list[str] = []
    try:
        parsed = yaml.safe_load(data.decode("utf-8-sig"))
    except (UnicodeError, yaml.YAMLError):
        warnings.append(f"Could not parse {path.name}.")
        return hooks, warnings
    if not isinstance(parsed, dict):
        return hooks, warnings
    repos = parsed.get("repos")
    if not isinstance(repos, list):
        return hooks, warnings
    seen = 0
    for repo_entry in repos:
        if not isinstance(repo_entry, dict):
            continue
        repo_url = str(repo_entry.get("repo", "")).strip().lower()
        repo_hooks = repo_entry.get("hooks")
        if not isinstance(repo_hooks, list):
            continue
        for hook in repo_hooks:
            if seen >= _MAX_PRECOMMIT_HOOKS:
                break
            seen += 1
            if not isinstance(hook, dict):
                continue
            hook_id = str(hook.get("id", "")).strip()
            hook_id_low = hook_id.lower()
            entry_cmd = str(hook.get("entry", "")).strip()
            entry_base = _entry_basename(entry_cmd)
            raw_args = hook.get("args")
            args = tuple(
                str(a) for a in raw_args if isinstance(a, (str, int, float))
            ) if isinstance(raw_args, list) else ()

            is_sqlfmt = (
                "sqlfmt" in repo_url
                or hook_id_low in {"sqlfmt", "sqlfmt-check"}
                or (repo_url == "local" and entry_base in {"sqlfmt", "sqlfmt.exe"})
            )
            is_sqlfluff = (
                "sqlfluff" in repo_url
                or hook_id_low in {"sqlfluff-fix", "sqlfluff-lint", "sqlfluff"}
                or (repo_url == "local" and entry_base in {"sqlfluff", "sqlfluff.exe"})
            )
            if is_sqlfmt:
                check_only = hook_id_low == "sqlfmt-check" or "--check" in args or "--diff" in args
                hooks.append(PreCommitFormatHook("sqlfmt", hook_id or "sqlfmt", not check_only, args, path))
            elif is_sqlfluff:
                entry_words = entry_cmd.lower().split()
                fixes = hook_id_low == "sqlfluff-fix" or ("fix" in entry_words and "lint" not in entry_words)
                hooks.append(PreCommitFormatHook("sqlfluff", hook_id or "sqlfluff", fixes, args, path))
    return hooks, warnings


def _merge_section(target: dict[str, dict[str, str]], section: str, values: dict[str, Any]) -> None:
    sec_key = section.strip().lower()
    bucket = target.setdefault(sec_key, {})
    for key, val in values.items():
        if not isinstance(key, str) or val is None:
            continue
        if isinstance(val, bool):
            bucket[key.strip().lower()] = "true" if val else "false"
        elif isinstance(val, (int, float, str)):
            bucket[key.strip().lower()] = str(val).strip()
        elif isinstance(val, list) and all(isinstance(item, (str, int, float)) for item in val):
            bucket[key.strip().lower()] = ",".join(str(item).strip() for item in val)


def _flatten_sqlfluff_toml(table: dict[str, Any], target: dict[str, dict[str, str]]) -> None:
    """Convert nested [tool.sqlfluff.*] TOML tables into INI-equivalent section names."""
    top_scalars = {k: v for k, v in table.items() if not isinstance(v, dict)}
    if top_scalars:
        _merge_section(target, "sqlfluff", top_scalars)
    if isinstance(core := table.get("core"), dict):
        _merge_section(target, "sqlfluff", {k: v for k, v in core.items() if not isinstance(v, dict)})
    if isinstance(indent := table.get("indentation"), dict):
        _merge_section(target, "sqlfluff:indentation", {k: v for k, v in indent.items() if not isinstance(v, dict)})
    if isinstance(templater := table.get("templater"), dict):
        _merge_section(target, "sqlfluff:templater", {k: v for k, v in templater.items() if not isinstance(v, dict)})
        for sub_name, sub_val in templater.items():
            if isinstance(sub_val, dict):
                _merge_section(
                    target,
                    f"sqlfluff:templater:{sub_name}",
                    {k: v for k, v in sub_val.items() if not isinstance(v, dict)},
                )

    def _walk_rules(node: dict[str, Any], parts: tuple[str, ...]) -> None:
        scalars = {k: v for k, v in node.items() if not isinstance(v, dict)}
        if scalars:
            sec = "sqlfluff:rules" if not parts else "sqlfluff:rules:" + ".".join(parts)
            _merge_section(target, sec, scalars)
        for key, val in node.items():
            if isinstance(val, dict):
                _walk_rules(val, (*parts, key))

    if isinstance(rules := table.get("rules"), dict):
        _walk_rules(rules, ())

    def _walk_layout(node: dict[str, Any], parts: tuple[str, ...]) -> None:
        scalars = {k: v for k, v in node.items() if not isinstance(v, dict)}
        if scalars:
            sec = "sqlfluff:layout" if not parts else "sqlfluff:layout:" + ":".join(parts)
            _merge_section(target, sec, scalars)
        for key, val in node.items():
            if isinstance(val, dict):
                _walk_layout(val, (*parts, key))

    if isinstance(layout := table.get("layout"), dict):
        _walk_layout(layout, ())


def _parse_ini_sqlfluff(
    path: Path, data: bytes, target: dict[str, dict[str, str]], *, require_section: bool
) -> tuple[bool, list[str]]:
    warnings: list[str] = []
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(data.decode("utf-8-sig"), source=str(path))
    except (UnicodeError, configparser.Error):
        if not require_section:
            warnings.append(f"Could not parse {path.name}.")
        return False, warnings
    matched = False
    for section in parser.sections():
        low = section.strip().lower()
        if low == "sqlfluff" or low.startswith("sqlfluff:"):
            matched = True
            _merge_section(target, low, dict(parser.items(section)))
    if not require_section:
        return True, warnings
    return matched, warnings


def _parse_int(value: str | None, *, low: int, high: int) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value.strip())
    except ValueError:
        return None
    return max(low, min(high, parsed))


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    low = value.strip().lower()
    if low in {"true", "1", "yes", "on"}:
        return True
    if low in {"false", "0", "no", "off"}:
        return False
    return None


def _map_case_policy(value: str | None) -> str:
    if not value:
        return "preserve"
    low = value.strip().lower()
    if low == "upper":
        return "upper"
    if low == "lower":
        return "lower"
    return "preserve"


def _rule_tokens(raw: str | None) -> set[str]:
    if not raw:
        return set()
    return {tok.strip().lower() for tok in _RULE_SPLIT.split(raw) if tok.strip()}


def _rule_enabled(aliases: tuple[str, ...], include_rules: set[str], exclude_rules: set[str]) -> bool:
    if any(alias in exclude_rules for alias in aliases):
        return False
    if include_rules and not (include_rules & {"all", "core"}):
        return any(alias in include_rules for alias in aliases)
    return True


def _sqlfluff_section_value(sections: dict[str, dict[str, str]], names: tuple[str, ...], keys: tuple[str, ...]) -> str | None:
    for sec in names:
        data = sections.get(sec)
        if not data:
            continue
        for key in keys:
            if key in data and data[key] != "":
                return data[key]
    return None


def _build_sqlfmt_profile(
    sqlfmt_opts: dict[str, Any],
    sqlfmt_excludes: list[tuple[Path, str]],
    pre_commit_hooks: tuple[PreCommitFormatHook, ...],
    user_profile: FormattingProfile,
    fallback_root: Path,
) -> tuple[FormattingProfile, RepoStyleHints]:
    line_length = 88
    dialect = "polyglot"
    excludes: list[tuple[Path, str]] = list(sqlfmt_excludes)

    raw_len = sqlfmt_opts.get("line_length")
    if isinstance(raw_len, int) and 20 <= raw_len <= 400:
        line_length = raw_len
    raw_dialect = sqlfmt_opts.get("dialect")
    if isinstance(raw_dialect, str) and raw_dialect.strip():
        dialect = raw_dialect.strip().lower()

    # Pre-commit CLI args override pyproject defaults when explicitly set.
    for hook in pre_commit_hooks:
        if hook.tool != "sqlfmt":
            continue
        base = hook.source.parent if hook.source is not None else fallback_root
        if (val := _flag_value(hook.args, ("--line-length", "-l"))) is not None:
            parsed = _parse_int(val, low=20, high=400)
            if parsed is not None:
                line_length = parsed
        if (val := _flag_value(hook.args, ("--dialect", "-d"))) is not None and val.strip():
            dialect = val.strip().lower()
        for i, arg in enumerate(hook.args):
            if arg == "--exclude" and i + 1 < len(hook.args):
                excludes.append((base, hook.args[i + 1]))
            elif arg.startswith("--exclude="):
                excludes.append((base, arg.split("=", 1)[1]))

    profile = FormattingProfile(
        keyword_case="lower",
        alias_case="preserve",
        identifier_case="preserve",
        type_case="lower",
        clause_alignment="left",
        comma_placement="trailing",
        projection_wrap=0,
        wrap_ctes=True,
        wrap_subqueries=True,
        wrap_joins=True,
        wrap_join_conditions=True,
        always_as=False,
        predicate_break="and",
        wrap_case=True,
        normalize_spacing=True,
        operator_spacing="space",
        comma_spacing="space",
        parenthesis_spacing="compact",
        indent_size=4,
        continuation_indent=4,
        use_tabs=False,
        format_as_you_type=user_profile.format_as_you_type,
    )
    rules = (
        "4-space indentation",
        "lowercase SQL keywords, types, and functions",
        "trailing commas",
        f"max line length {line_length}",
    )
    hints = RepoStyleHints(
        function_case="lower",
        literal_case="lower",
        line_length=line_length,
        dialect=dialect,
        templater="",
        sqlfmt_exclude=tuple(dict.fromkeys(excludes)),
        rules_summary=rules,
    )
    return profile, hints


def _build_sqlfluff_profile(
    sections: dict[str, dict[str, str]],
    pre_commit_hooks: tuple[PreCommitFormatHook, ...],
    user_profile: FormattingProfile,
) -> tuple[FormattingProfile, RepoStyleHints, bool]:
    core = sections.get("sqlfluff", {})
    indent_sec = sections.get("sqlfluff:indentation", {})

    dialect = core.get("dialect", "").strip().lower()
    templater = core.get("templater", "").strip().lower()
    include_rules = _rule_tokens(core.get("rules"))
    exclude_rules = _rule_tokens(core.get("exclude_rules"))
    max_line_length = _parse_int(core.get("max_line_length"), low=0, high=1000)

    for hook in pre_commit_hooks:
        if hook.tool != "sqlfluff":
            continue
        if (val := _flag_value(hook.args, ("--dialect", "-d"))) and not dialect:
            dialect = val.strip().lower()
        if (val := _flag_value(hook.args, ("--templater", "-t"))) and not templater:
            templater = val.strip().lower()
        if (val := _flag_value(hook.args, ("--rules", "-r"))) and not include_rules:
            include_rules |= _rule_tokens(val)
        if val := _flag_value(hook.args, ("--exclude-rules", "-e")):
            exclude_rules |= _rule_tokens(val)

    has_dbt_templater_sec = "sqlfluff:templater:dbt" in sections
    uses_dbt_templater = templater == "dbt" or (not templater and has_dbt_templater_sec)

    # Indentation
    indent_unit = (indent_sec.get("indent_unit") or core.get("indent_unit") or "space").strip().lower()
    use_tabs = indent_unit == "tab"
    tab_space_size = _parse_int(
        indent_sec.get("tab_space_size") or core.get("tab_space_size"),
        low=1,
        high=16,
    ) or 4
    indented_using_on = _parse_bool(indent_sec.get("indented_using_on"))
    wrap_join_conditions = True if indented_using_on is None else indented_using_on

    # Casing
    keyword_case = "preserve"
    if _rule_enabled(("cp01", "l010", "capitalisation.keywords", "capitalisation", "cp"), include_rules, exclude_rules):
        keyword_case = _map_case_policy(_sqlfluff_section_value(
            sections,
            ("sqlfluff:rules:capitalisation.keywords", "sqlfluff:rules:l010"),
            ("capitalisation_policy",),
        ))

    identifier_case = "preserve"
    alias_case = "preserve"
    if _rule_enabled(("cp02", "l014", "capitalisation.identifiers", "capitalisation", "cp"), include_rules, exclude_rules):
        identifier_case = _map_case_policy(_sqlfluff_section_value(
            sections,
            ("sqlfluff:rules:capitalisation.identifiers", "sqlfluff:rules:l014"),
            ("extended_capitalisation_policy", "capitalisation_policy"),
        ))
        alias_case = identifier_case

    function_case = "preserve"
    if _rule_enabled(("cp03", "l030", "capitalisation.functions", "capitalisation", "cp"), include_rules, exclude_rules):
        function_case = _map_case_policy(_sqlfluff_section_value(
            sections,
            ("sqlfluff:rules:capitalisation.functions", "sqlfluff:rules:l030"),
            ("extended_capitalisation_policy", "capitalisation_policy"),
        ))

    literal_case = "preserve"
    if _rule_enabled(("cp04", "l040", "capitalisation.literals", "capitalisation", "cp"), include_rules, exclude_rules):
        literal_case = _map_case_policy(_sqlfluff_section_value(
            sections,
            ("sqlfluff:rules:capitalisation.literals", "sqlfluff:rules:l040"),
            ("capitalisation_policy",),
        ))

    type_case = "preserve"
    if _rule_enabled(("cp05", "l063", "capitalisation.types", "capitalisation", "cp"), include_rules, exclude_rules):
        type_case = _map_case_policy(_sqlfluff_section_value(
            sections,
            ("sqlfluff:rules:capitalisation.types", "sqlfluff:rules:l063"),
            ("extended_capitalisation_policy", "capitalisation_policy"),
        ))

    # Commas
    comma_placement = "preserve"
    if _rule_enabled(("lt04", "l019", "layout.commas", "layout", "lt"), include_rules, exclude_rules):
        comma_raw = _sqlfluff_section_value(
            sections,
            ("sqlfluff:layout:type:comma", "sqlfluff:rules:layout.commas", "sqlfluff:rules:l019"),
            ("line_position", "comma_style"),
        )
        if comma_raw:
            low = comma_raw.strip().lower()
            if low in {"leading", "trailing"}:
                comma_placement = low
        else:
            comma_placement = "trailing"  # SQLFluff's LT04 default is trailing.

    # Aliasing (AS)
    always_as = False
    if _rule_enabled(("al01", "l011", "aliasing.table", "aliasing", "al"), include_rules, exclude_rules):
        table_alias = _sqlfluff_section_value(
            sections,
            ("sqlfluff:rules:aliasing.table", "sqlfluff:rules:l011"),
            ("aliasing",),
        )
        if table_alias and table_alias.strip().lower() == "explicit":
            always_as = True
    if not always_as and _rule_enabled(("al02", "l012", "aliasing.column", "aliasing", "al"), include_rules, exclude_rules):
        col_alias = _sqlfluff_section_value(
            sections,
            ("sqlfluff:rules:aliasing.column", "sqlfluff:rules:l012"),
            ("aliasing",),
        )
        if col_alias and col_alias.strip().lower() == "explicit":
            always_as = True

    # Binary operator line breaks
    predicate_break = "and"
    if _rule_enabled(("lt03", "l007", "layout.operators", "layout", "lt"), include_rules, exclude_rules):
        op_pos = _sqlfluff_section_value(
            sections,
            ("sqlfluff:layout:type:binary_operator", "sqlfluff:rules:l007"),
            ("line_position", "operator_new_lines"),
        )
        if op_pos and op_pos.strip().lower() in {"trailing", "after"}:
            predicate_break = "preserve"

    profile = FormattingProfile(
        keyword_case=keyword_case,
        alias_case=alias_case,
        identifier_case=identifier_case,
        type_case=type_case,
        clause_alignment="left",
        comma_placement=comma_placement,
        projection_wrap=0,
        wrap_ctes=True,
        wrap_subqueries=True,
        wrap_joins=True,
        wrap_join_conditions=wrap_join_conditions,
        always_as=always_as,
        predicate_break=predicate_break,
        wrap_case=True,
        normalize_spacing=True,
        operator_spacing="inherit",
        comma_spacing="inherit",
        parenthesis_spacing="inherit",
        indent_size=tab_space_size,
        continuation_indent=tab_space_size,
        use_tabs=use_tabs,
        format_as_you_type=user_profile.format_as_you_type,
    )

    rules: list[str] = [
        "tab indentation" if use_tabs else f"{tab_space_size}-space indentation",
    ]
    if keyword_case != "preserve":
        rules.append(f"{keyword_case}case SQL keywords")
    if identifier_case != "preserve":
        rules.append(f"{identifier_case}case identifiers/aliases")
    if type_case != "preserve":
        rules.append(f"{type_case}case data types")
    if function_case != "preserve":
        rules.append(f"{function_case}case function names")
    if comma_placement != "preserve":
        rules.append(f"{comma_placement} commas")
    if always_as:
        rules.append("explicit AS for aliases")
    if max_line_length and max_line_length > 0:
        rules.append(f"max line length {max_line_length}")

    hints = RepoStyleHints(
        function_case=function_case,
        literal_case=literal_case,
        line_length=max_line_length if max_line_length and max_line_length > 0 else None,
        dialect=dialect,
        templater="dbt" if uses_dbt_templater else templater,
        rules_summary=tuple(rules),
    )
    return profile, hints, uses_dbt_templater


def find_formatter_executable(
    tool: Literal["sqlfmt", "sqlfluff"],
    project_root: Path,
    *,
    repo_root: Path | None = None,
    override: str = "",
) -> tuple[Path | None, str]:
    """Locate an installed native executable without invoking it."""
    expected = tool + (".exe" if os.name == "nt" else "")

    if override.strip():
        try:
            candidate = Path(override.strip()).expanduser()
            if candidate.is_dir():
                sub = candidate / ("Scripts" if os.name == "nt" else "bin") / expected
                candidate = sub if _native_dbt(sub) else candidate / expected
            if candidate.is_absolute() and candidate.name.lower() == expected and _native_dbt(candidate):
                return candidate, "override"
        except (OSError, ValueError):
            pass
        return None, "invalid-override"

    def _in_env(env_dir: Path) -> Path | None:
        candidates = (
            (env_dir / "Scripts" / expected, env_dir / expected)
            if os.name == "nt"
            else (env_dir / "bin" / expected, env_dir / expected)
        )
        return next((item for item in candidates if _native_dbt(item)), None)

    search_roots: list[tuple[Path, str]] = []
    seen_dirs: set[Path] = set()
    for base in (project_root, repo_root):
        if base is None:
            continue
        for name in (".venv", "venv"):
            folder = base / name
            if folder not in seen_dirs:
                seen_dirs.add(folder)
                search_roots.append((folder, name))
    for env_key in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        raw = os.environ.get(env_key, "").strip()
        if not raw:
            continue
        try:
            folder = Path(raw).expanduser()
            if folder.is_absolute() and folder not in seen_dirs:
                seen_dirs.add(folder)
                search_roots.append((folder, env_key))
        except (OSError, ValueError):
            continue

    for folder, label in search_roots:
        if found := _in_env(folder):
            return found, label

    for entry in os.get_exec_path():
        if not entry:
            continue
        try:
            folder = Path(entry.strip('"') if os.name == "nt" else entry)
            if not folder.is_absolute():
                continue
            candidate = folder / expected
            if _native_dbt(candidate):
                return candidate, "PATH"
        except (OSError, ValueError):
            continue

    return None, ""


def _digest_controls(root: Path, files: dict[Path, bytes]) -> str:
    hasher = hashlib.sha256()
    for path in sorted(files, key=lambda p: str(p).casefold()):
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            rel = str(path)
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(hashlib.sha256(files[path]).digest())
        hasher.update(b"\0")
    return hasher.hexdigest()


def repo_formatter_trust_fingerprint(
    root: Path,
    tool: str,
    executable: Path | None,
    config_digest: str,
) -> str:
    """Deterministic SHA-256 tying workspace CLI trust to exact config bytes and binary."""
    if tool not in {"sqlfmt", "sqlfluff"} or executable is None:
        return ""
    hasher = hashlib.sha256()
    hasher.update(str(root.resolve()).casefold().encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(tool.encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(str(executable.resolve()).casefold().encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(config_digest.encode("utf-8"))
    return hasher.hexdigest()


def _format_summary(
    tool: ResolvedFormatterTool,
    config_files: tuple[Path, ...],
    profile: FormattingProfile,
    root: Path,
) -> str:
    if tool == "native":
        return "Built-in DataPug formatter"
    label = "sqlfmt" if tool == "sqlfmt" else "SQLFluff"
    names: list[str] = []
    for path in config_files:
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            rel = path.name
        if rel not in names:
            names.append(rel)
    source = ", ".join(names[:2]) + ("…" if len(names) > 2 else "") if names else "defaults"
    indent = "tabs" if profile.use_tabs else f"{profile.indent_size} spaces"
    parts = [source, indent]
    if profile.keyword_case != "preserve":
        parts.append(f"{profile.keyword_case} keywords")
    if profile.comma_placement != "preserve":
        parts.append(f"{profile.comma_placement} commas")
    return f"{label} ({' · '.join(parts)})"


def detect_repo_formatting(
    project_dir: str | Path,
    *,
    repo_root: Path | None = None,
    file_path: str = "",
    mode: RepoFormatterMode = "auto",
    executable_override: str = "",
    user_profile: FormattingProfile = DEFAULT_FORMATTING,
) -> RepoFormatConfig:
    """Inspect repo & dbt project roots offline and resolve active formatting behavior."""
    project_root = _safe_root(project_dir)
    if mode not in REPO_FORMATTER_MODE_KEYS:
        mode = "auto"
    if mode == "native":
        return native_repo_format_config(project_root, user_profile, mode="native")

    resolved_repo = _safe_root(repo_root) if repo_root is not None else enclosing_repo_root(project_root)
    config_root = resolved_repo if project_root.is_relative_to(resolved_repo) else project_root
    dirs = _ancestor_dirs(config_root, project_root, file_path)

    warnings: list[str] = []
    control_bytes: dict[Path, bytes] = {}
    pre_commit_hooks: list[PreCommitFormatHook] = []

    # 1. Inspect .pre-commit-config.yaml at repo root and project root.
    pc_dirs = (config_root, project_root) if config_root != project_root else (config_root,)
    for folder in pc_dirs:
        pc_path = folder / ".pre-commit-config.yaml"
        if (data := _read_config_bytes(pc_path)) is not None:
            hooks, pc_warnings = _parse_pre_commit(pc_path, data)
            warnings.extend(pc_warnings)
            if hooks:
                control_bytes[pc_path] = data
                pre_commit_hooks.extend(hooks)

    # 2. Walk outermost -> innermost collecting sqlfmt & sqlfluff settings.
    sqlfmt_detected = any(hook.tool == "sqlfmt" for hook in pre_commit_hooks)
    sqlfluff_detected = any(hook.tool == "sqlfluff" for hook in pre_commit_hooks)
    sqlfmt_opts: dict[str, Any] = {}
    sqlfmt_excludes: list[tuple[Path, str]] = []
    sqlfluff_sections: dict[str, dict[str, str]] = {}
    sqlfmt_files: list[Path] = [h.source for h in pre_commit_hooks if h.tool == "sqlfmt" and h.source is not None]
    sqlfluff_files: list[Path] = [h.source for h in pre_commit_hooks if h.tool == "sqlfluff" and h.source is not None]
    sqlfluff_ignore_files: list[Path] = []

    for folder in dirs:
        # Legacy INI files (lowest precedence within a directory).
        for ini_name in _LEGACY_INI_FILES:
            ini_path = folder / ini_name
            if (data := _read_config_bytes(ini_path)) is not None:
                matched, ini_warnings = _parse_ini_sqlfluff(ini_path, data, sqlfluff_sections, require_section=True)
                warnings.extend(ini_warnings)
                if matched:
                    sqlfluff_detected = True
                    sqlfluff_files.append(ini_path)
                    control_bytes[ini_path] = data

        # pyproject.toml ([tool.sqlfmt] and/or [tool.sqlfluff]).
        py_path = folder / "pyproject.toml"
        if (data := _read_config_bytes(py_path)) is not None:
            try:
                parsed = tomllib.loads(data.decode("utf-8-sig"))
            except (UnicodeError, tomllib.TOMLDecodeError):
                warnings.append(f"Could not parse {py_path.name}.")
            else:
                tool_table = parsed.get("tool") if isinstance(parsed, dict) else None
                if isinstance(tool_table, dict):
                    if isinstance(sf := tool_table.get("sqlfmt"), dict):
                        sqlfmt_detected = True
                        sqlfmt_opts.update(sf)
                        if isinstance(raw_ex := sf.get("exclude"), list):
                            sqlfmt_excludes.extend(
                                (folder, item.strip())
                                for item in raw_ex
                                if isinstance(item, str) and item.strip()
                            )
                        sqlfmt_files.append(py_path)
                        control_bytes[py_path] = data
                    if isinstance(fluff := tool_table.get("sqlfluff"), dict):
                        sqlfluff_detected = True
                        _flatten_sqlfluff_toml(fluff, sqlfluff_sections)
                        sqlfluff_files.append(py_path)
                        control_bytes[py_path] = data

        # .sqlfluff (highest precedence within a directory).
        fluff_path = folder / ".sqlfluff"
        if (data := _read_config_bytes(fluff_path)) is not None:
            matched, fluff_warnings = _parse_ini_sqlfluff(fluff_path, data, sqlfluff_sections, require_section=False)
            warnings.extend(fluff_warnings)
            if matched:
                sqlfluff_detected = True
                sqlfluff_files.append(fluff_path)
                control_bytes[fluff_path] = data

        # .sqlfluffignore (included in controls for trust & cache invalidation).
        ignore_path = folder / ".sqlfluffignore"
        if (data := _read_config_bytes(ignore_path)) is not None:
            sqlfluff_ignore_files.append(ignore_path)
            control_bytes[ignore_path] = data

    # 3. Choose the resolved formatter tool.
    detected: list[str] = []
    if sqlfmt_detected:
        detected.append("sqlfmt")
    if sqlfluff_detected:
        detected.append("sqlfluff")

    hooks_tuple = tuple(pre_commit_hooks)
    resolved_tool: Literal["sqlfmt", "sqlfluff"]
    if mode == "sqlfmt":
        resolved_tool = "sqlfmt"
        if "sqlfmt" not in detected:
            warnings.append("No repo sqlfmt config found; using sqlfmt default settings.")
    elif mode == "sqlfluff":
        resolved_tool = "sqlfluff"
        if "sqlfluff" not in detected:
            warnings.append("No repo sqlfluff config found; using sqlfluff default settings.")
    elif sqlfmt_detected and sqlfluff_detected:
        if any(h.tool == "sqlfmt" for h in hooks_tuple):
            resolved_tool = "sqlfmt"
        elif any(h.tool == "sqlfluff" and h.fixes for h in hooks_tuple):
            resolved_tool = "sqlfluff"
        else:
            resolved_tool = "sqlfmt"
    elif sqlfmt_detected:
        resolved_tool = "sqlfmt"
    elif sqlfluff_detected:
        resolved_tool = "sqlfluff"
    else:
        return native_repo_format_config(project_root, user_profile, mode=mode)

    # 4. Derive FormattingProfile + RepoStyleHints.
    uses_dbt_templater = False
    if resolved_tool == "sqlfmt":
        profile, hints = _build_sqlfmt_profile(sqlfmt_opts, sqlfmt_excludes, hooks_tuple, user_profile, config_root)
        active_files = tuple(dict.fromkeys(sqlfmt_files))
        active_controls = {p: control_bytes[p] for p in active_files if p in control_bytes}
    else:
        profile, hints, uses_dbt_templater = _build_sqlfluff_profile(sqlfluff_sections, hooks_tuple, user_profile)
        active_files = tuple(dict.fromkeys(sqlfluff_files))
        control_list = (*active_files, *sqlfluff_ignore_files)
        active_controls = {p: control_bytes[p] for p in control_list if p in control_bytes}

    # Narrow effective config_root to project_root if all active configs live inside project_root.
    if active_files and all(p.is_relative_to(project_root) for p in active_files):
        effective_root = project_root
    else:
        effective_root = config_root

    executable, exe_source = find_formatter_executable(
        resolved_tool,
        project_root,
        repo_root=config_root,
        override=executable_override,
    )
    if exe_source == "invalid-override":
        warnings.append(f"Configured {resolved_tool} executable override is not a valid native executable.")
    elif executable is None:
        warnings.append(f"{resolved_tool} CLI not found in .venv or PATH; using matched DataPug built-in settings.")

    config_digest = _digest_controls(effective_root, active_controls)
    fingerprint = repo_formatter_trust_fingerprint(effective_root, resolved_tool, executable, config_digest)
    summary = _format_summary(resolved_tool, active_files, profile, effective_root)

    return RepoFormatConfig(
        tool=resolved_tool,
        mode=mode,
        detected_tools=tuple(detected),
        root=effective_root,
        project_root=project_root,
        config_files=active_files,
        control_files=tuple(sorted(active_controls, key=lambda p: str(p).casefold())),
        profile=profile,
        hints=hints,
        executable=executable,
        executable_source=exe_source,
        trust_fingerprint=fingerprint,
        config_digest=config_digest,
        summary=summary,
        pre_commit_hooks=hooks_tuple,
        warnings=tuple(dict.fromkeys(warnings)),
        uses_dbt_templater=uses_dbt_templater,
    )


def is_sqlfmt_excluded(config: RepoFormatConfig, relative_path: str) -> bool:
    """Check whether a project-relative SQL path matches [tool.sqlfmt] exclude patterns."""
    if not config.hints.sqlfmt_exclude:
        return False
    norm = relative_path.replace("\\", "/").lstrip("./")
    full = config.project_root / norm
    grouped: dict[Path, list[str]] = {}
    for base, pattern in config.hints.sqlfmt_exclude:
        grouped.setdefault(base, []).append(pattern)
    for base, patterns in grouped.items():
        try:
            rel = full.relative_to(base).as_posix()
        except ValueError:
            continue
        try:
            spec = pathspec.PathSpec.from_lines("gitignore", patterns)
        except ValueError:
            continue
        if spec.match_file(rel):
            return True
    return False


def is_sqlfluff_ignored(project_root: Path, config_root: Path, relative_path: str) -> bool:
    """Check nested .sqlfluffignore files from config_root down to the target file."""
    norm = relative_path.replace("\\", "/").lstrip("./")
    full = project_root / norm
    for folder in _ancestor_dirs(config_root, project_root, norm):
        ignore_path = folder / ".sqlfluffignore"
        data = _read_config_bytes(ignore_path)
        if data is None:
            continue
        try:
            rel = full.relative_to(folder).as_posix()
            spec = pathspec.PathSpec.from_lines("gitignore", data.decode("utf-8-sig").splitlines())
            if spec.match_file(rel):
                return True
        except (ValueError, UnicodeError):
            continue
    return False


def repo_style_guidance(config: RepoFormatConfig | None) -> str:
    """Return a sanitized, fixed-vocabulary SQL style note for AI prompts.

    Uses only validated enum and integer fields from RepoFormatConfig — never raw
    bytes or comments from repository configuration files.
    """
    if config is None or not config.is_repo_managed or not config.hints.rules_summary:
        return ""
    tool_name = "sqlfmt" if config.tool == "sqlfmt" else "SQLFluff"
    joined = ", ".join(config.hints.rules_summary)
    return (
        f"Repository SQL formatting ({tool_name}): {joined}. "
        "Follow these indentation, casing, and comma conventions when generating or editing SQL "
        "so inline Git diffs stay minimal and consistent with the repository formatter."
    )
