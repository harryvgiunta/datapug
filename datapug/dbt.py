"""Offline dbt SQL conversion; never invokes a dbt runtime.

Relation names come from manifest artifacts or literal source YAML, never
schema guesses. Explicit query previews may also render Jinja.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from hashlib import sha256
import json
import ntpath
import os
from pathlib import Path, PurePosixPath
import re
import stat
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Callable, TypeGuard

import yaml
from jinja2 import TemplateError, TemplateSyntaxError

from datapug.dbt_jinja import render_template, syntax_span
from datapug.sql import (
    SqlError, Token, _relation_end, _relation_sites, copied_span, lex_sql, line_column, relation_parts,
    quote_identifier, split_statements,
)

if TYPE_CHECKING:
    from datapug.dbt_profiles import DbtTarget


_JINJA_OPEN = re.compile(r"\{[{%#]")
_NO_DEFAULT = object()
_JINJA_PART = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{}'"]''', re.DOTALL)
_MAX_PROJECT_FILE = 2 * 1024 * 1024
_MAX_YAML_NODES = 40_000
_MAX_YAML_DEPTH = 128
_MAX_ARTIFACT = 32 * 1024 * 1024
_ARTIFACT_SCHEMA = re.compile(r"https://schemas\.getdbt\.com/dbt/manifest/v(?:[4-9]|1\d)\.json\Z")


class DbtError(ValueError):
    """An actionable project or conversion error, safe to show in the form."""

    def __init__(self, message: str, *, run_message: str = "", run_span: tuple[int, int] | None = None) -> None:
        super().__init__(message)
        # Unlike a project form, a Run status must not echo file paths, literals, or variable values.
        self.run_message = run_message
        self.run_span = run_span
        self.line_only = False
        self.expanded_location: tuple[int, int] | None = None


class DbtCompileRequired(DbtError):
    """The current saved model needs a fresh dbt compile to show SQL."""

    def __init__(self, reason: str, hint: str = "", *, run_message: str = "", run_span: tuple[int, int] | None = None) -> None:
        self.reason = reason.rstrip(". ") + "."
        super().__init__(f"{self.reason} {hint}" if hint else self.reason,
                         run_message=run_message or "dbt requires current compiled SQL. Compile the saved model for the selected target.",
                         run_span=run_span)


class _NeedsCompiled(DbtError):
    """The offline context could not resolve a dbt template."""


class _UnclosedExpression(_NeedsCompiled):
    """The opening delimiter is known even though the remainder is not a complete expression."""


def has_query_jinja(document: str, *, dialect: str = "postgres", dbt_file: bool = False) -> bool:
    """dbt templates the whole file; ordinary SQL strings and comments are opaque."""
    if not _JINJA_OPEN.search(document):
        return False
    if dbt_file:
        return True
    try:
        tokens = lex_sql(document, dialect=dialect)
    except SqlError as exc:
        # An opener before the broken SQL token may introduce escaped Jinja
        # literals. Markers inside that token are just unfinished SQL text.
        if exc.span is None:
            return False
        tokens = lex_sql(document[:exc.span[0]], dialect=dialect)
    return any(token.kind == "symbol" and _JINJA_OPEN.match(document, token.start) for token in tokens)


_SAFE_LOADER: type[yaml.SafeLoader] = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_BASE_LOADER: type[yaml.BaseLoader] = getattr(yaml, "CBaseLoader", yaml.BaseLoader)


class _UniqueLoader(_SAFE_LOADER):  # type: ignore[valid-type, misc]
    def construct_object(self, node, deep=False):
        try:
            return super().construct_object(node, deep=deep)
        except (LookupError, AttributeError, TypeError, ValueError, OverflowError) as exc:
            if not isinstance(node, yaml.ScalarNode):
                raise
            # SafeLoader's explicit tags can raise plain Python errors without a YAML mark.
            raise yaml.MarkedYAMLError(problem="Invalid YAML scalar value.", problem_mark=node.start_mark) from exc

    def get_single_node(self):
        node = super().get_single_node()
        # Charge each alias occurrence: SafeLoader expands merge keys before
        # constructing mappings. A small graph can describe enormous work.
        pending = [(node, 0)] if node is not None else []
        count = len(pending)
        while pending:
            current, depth = pending.pop()
            mapping = isinstance(current, yaml.MappingNode)
            if not mapping and not isinstance(current, yaml.SequenceNode):
                continue
            count += len(current.value) * (2 if mapping else 1)
            if count > _MAX_YAML_NODES or depth >= _MAX_YAML_DEPTH:
                raise yaml.MarkedYAMLError(problem="Document exceeds the YAML analysis limit.",
                                           problem_mark=current.start_mark)
            if mapping:
                pending.extend((child, depth + 1) for pair in current.value for child in pair)
            else:
                pending.extend((child, depth + 1) for child in current.value)
        return node


def _mapping(loader: _UniqueLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    # Flatten YAML merges before constructing values, but reject explicit duplicate
    # keys rather than silently discarding project configuration.
    keys = [loader.construct_object(key, deep=deep) for key, _ in node.value
            if key.tag != "tag:yaml.org,2002:merge"]
    try:
        if len(keys) != len(set(keys)):
            raise DbtError("Duplicate YAML keys: resolve them before exchanging this project.")
    except TypeError as exc:
        raise DbtError("YAML mapping keys must be scalar values.") from exc
    loader.flatten_mapping(node)
    return _SAFE_LOADER.construct_mapping(loader, node, deep=deep)


_UniqueLoader.add_constructor("tag:yaml.org,2002:map", _mapping)


def _refine_yaml_error(text: str, exc: Exception) -> Exception:
    """Re-parse broken YAML with pure-Python SafeLoader to preserve exact error marks and EOF hints."""
    if (
        _SAFE_LOADER is yaml.SafeLoader
        or not isinstance(exc, yaml.YAMLError)
        or isinstance(exc.__cause__, DbtError)
        or getattr(exc, "problem", "") in {"Document exceeds the YAML analysis limit.", "Invalid YAML scalar value."}
    ):
        return exc
    try:
        yaml.load(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as py_exc:
        return py_exc
    except Exception:
        return exc
    return exc


def _yaml(text: str, path: Path, *, allow_empty: bool = False) -> dict:
    if len(text) > _MAX_PROJECT_FILE:
        raise DbtError(f"{path.name} exceeds the project YAML size limit.")
    # Loader diagnostics may quote an entire secret-bearing source line.
    try:
        value = yaml.load(text, Loader=_UniqueLoader)
    except DbtError:
        raise
    except (yaml.YAMLError, RecursionError, TypeError, ValueError, OverflowError, LookupError, AttributeError) as exc:
        exc = _refine_yaml_error(text, exc)
        mark = getattr(exc, 'problem_mark', None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        hint = yaml_error_hint(exc)
        raise DbtError(f"Invalid YAML in {path.name}{where}. {hint}",
                       run_message=f"Invalid dbt project YAML{where}. {hint}") from None
    if value is None and allow_empty:
        return {}
    if not isinstance(value, dict):
        raise DbtError(f"{path.name} must contain a YAML mapping.")
    return value


def _variable_owner(project: dict, separate: dict | None) -> tuple[str, dict]:
    """Core 1.12 consumes the nested vars mapping, not the whole vars.yml document."""
    primary = project.get("vars", {})
    other = separate.get("vars", {}) if separate is not None else {}
    if not isinstance(primary, dict) or not isinstance(other, dict):
        raise DbtError("The vars key must contain a YAML mapping in dbt_project.yml or vars.yml.")
    if primary and other:
        raise DbtError("Variables cannot be defined in both dbt_project.yml and vars.yml. Choose one owner in Files.")
    if primary or separate is None:
        return "dbt_project.yml", primary
    return "vars.yml", other


def yaml_error_hint(exc: Exception) -> str:
    reason = getattr(exc, 'problem', '') or ''
    if reason in {'Document exceeds the YAML analysis limit.', 'Invalid YAML scalar value.'}:
        return reason
    if isinstance(exc.__cause__, DbtError):
        return str(exc.__cause__)  # Fixed duplicate/non-scalar mapping key errors from our loader.
    if reason.startswith('expected') and '<stream end>' in reason:
        return 'Unexpected end of YAML. Check for an unclosed sequence, mapping or quote.'
    if 'mapping values are not allowed' in reason:
        return 'Check mapping indentation and quote values that contain a colon.'
    return 'Check indentation, delimiters and mapping keys.'


def _literal(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value) and not any(
        marker in value for marker in ("{{", "{%", "{#", "\x00")
    )


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _safe_root(value: str | Path) -> Path:
    if not str(value).strip():
        raise DbtError("Choose a local project directory containing dbt_project.yml.")
    try:
        original = Path(value).expanduser()
    except RuntimeError as exc:
        raise DbtError("Choose an existing local project directory.") from exc
    if ".." in original.parts:
        raise DbtError("Project paths cannot contain '..' traversal.")
    root = original.absolute()
    if any(_linked(item) for item in (root, *root.parents)):
        raise DbtError("Symlink/junction project paths are refused; choose the real directory.")
    if not root.is_dir():
        raise DbtError(f"Project directory does not exist: {root}")
    return root.resolve()


def _relative(value: str) -> Path:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise DbtError("Use a nonempty project-relative path with '/' separators.")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise DbtError(f"Absolute paths and '..' traversal are refused: {value}")
    if any(ntpath.isreserved(part) for part in path.parts):
        raise DbtError("Project paths cannot contain reserved names or control characters.")
    if any(part.lower() in {"profiles.yml", "profiles.yaml"} for part in path.parts):
        raise DbtError("Credential profiles are not accessible as dbt project files.")
    return Path(*path.parts)


def _artifact_directory(config: dict, target: DbtTarget | None) -> Path:
    directory = _relative(config.get("target-path", "target"))
    if target:
        directory /= _relative(target.name)
    protected = [Path("dbt_packages"), Path("dbt_modules"), Path("logs")]
    protected.extend(_relative(config[key]) for key in ("packages-install-path", "log-path") if key in config)
    if any(part.startswith(".") for part in directory.parts) or any(
            directory.is_relative_to(path) for path in protected):
        raise DbtError("target-path cannot point into a hidden, package or log directory.")
    return directory


def _read_bytes(path: Path, limit: int) -> bytes:
    if not stat.S_ISREG(path.stat().st_mode):
        raise DbtError(f"{path.name} is not a regular file.")
    with path.open("rb") as handle:
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise DbtError(f"{path.name} exceeds the offline file size limit.")
    return content


_ARTIFACT_CACHE: dict[str, tuple[tuple[int, int, int, int], dict]] = {}
_ARTIFACT_CACHE_LIMIT = 8


def _read_artifact(path: Path) -> dict:
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise
    except OSError:
        info = None
    cache_key = str(path)
    stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) if info is not None and stat.S_ISREG(info.st_mode) else None
    if stamp is not None and not _linked(path):
        cached = _ARTIFACT_CACHE.get(cache_key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
    content = _read_bytes(path, _MAX_ARTIFACT)
    try:
        value = json.loads(content.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise DbtError(f"Invalid {path.name}; regenerate it with dbt.") from None
    if not isinstance(value, dict):
        raise DbtError(f"{path.name} must contain an object.")
    if stamp is not None:
        if len(_ARTIFACT_CACHE) >= _ARTIFACT_CACHE_LIMIT:
            _ARTIFACT_CACHE.pop(next(iter(_ARTIFACT_CACHE)))
        _ARTIFACT_CACHE[cache_key] = (stamp, value)
    return value


def _load_manifest(directory: Path, resolve: Callable[[str], Path], project: str,
                   target: DbtTarget | None) -> dict:
    try:
        manifest = _read_artifact(resolve((directory / "manifest.json").as_posix()))
    except FileNotFoundError:
        if target:
            raise DbtError(f"No manifest.json in {directory.as_posix()} for target {target.name!r}.") from None
        return {}
    header = manifest.get("metadata", {})
    if not isinstance(header, dict):
        raise DbtError("manifest.json metadata must contain an object.")
    version = header.get("dbt_schema_version")
    if version is not None and (not isinstance(version, str) or not _ARTIFACT_SCHEMA.fullmatch(version)):
        raise DbtError("manifest.json has an unrecognized dbt schema version.")
    name = header.get("project_name")
    if (target or name is not None) and name != project:
        raise DbtError("manifest.json belongs to a different dbt project or has no project identity.")
    if not target:
        return manifest
    if target.adapter and header.get("adapter_type") != target.adapter:
        raise DbtError(f"manifest.json does not match the adapter for target {target.name!r}.")
    try:
        results = _read_artifact(resolve((directory / "run_results.json").as_posix()))
    except FileNotFoundError:
        raise DbtError(f"No run_results.json to verify target {target.name!r}.") from None
    invocation = header.get("invocation_id")
    result_header, args = results.get("metadata"), results.get("args")
    if not (isinstance(invocation, str) and invocation and isinstance(result_header, dict)
            and result_header.get("invocation_id") == invocation and isinstance(args, dict)):
        raise DbtError(f"Artifacts for target {target.name!r} do not share a dbt invocation.")
    profiles_dir = args.get("profiles_dir")
    if not (args.get("target") == target.name and args.get("profile") == target.profile
            and isinstance(profiles_dir, str)
            and os.path.normcase(str(Path(profiles_dir))) == os.path.normcase(str(target.profiles_dir))):
        raise DbtError(f"Artifacts in {directory.as_posix()} were not compiled for profile {target.profile!r}, "
                       f"target {target.name!r}, with the selected profiles directory.")
    return manifest


@dataclass(frozen=True)
class ImportedModel:
    sql: str
    name: str
    materialized: str
    description: str
    config: dict[str, Any]
    used_compiled: bool = False


@dataclass(frozen=True)
class _Relation:
    kind: str
    package: str
    name: str
    relation: str
    source: str = ""
    version: Any = None
    latest_version: Any = None
    database: str = ""

    def expression(self) -> str:
        if self.kind == "source":
            call = f"source({self.source!r}, {self.name!r})"
        else:
            args = f"{self.package!r}, {self.name!r}"
            if self.version is not None:
                args += f", version={self.version!r}"
            call = f"ref({args})"
        return "{{ " + call + " }}"


def _name(token: Token, dialect: str) -> str:
    return (relation_parts(token.text, dialect=dialect) or (token.text,))[0]


def _cte_ranges(tokens: tuple[Token, ...], dialect: str) -> list[tuple[str, int, int]]:
    """Record lexical CTE visibility, including nested WITH and recursive bodies."""
    pairs: dict[int, int] = {}
    stack: list[int] = []
    enclosing: dict[int, int | None] = {}
    for i, token in enumerate(tokens):
        enclosing[i] = stack[-1] if stack else None
        if token.kind == "symbol" and token.text == "(":
            stack.append(i)
        elif token.kind == "symbol" and token.text == ")" and stack:
            pairs[stack.pop()] = i
    ranges = []
    for i, token in enumerate(tokens):
        if token.kind != "word" or token.text.upper() != "WITH":
            continue
        parent = enclosing[i]
        end = pairs.get(parent, len(tokens)) if parent is not None else len(tokens)
        j = i + 1
        recursive = j < len(tokens) and tokens[j].text.upper() == "RECURSIVE"
        j += int(recursive)
        definitions = []
        while j < end and tokens[j].kind in {"word", "quoted_identifier"}:
            name = _name(tokens[j], dialect)
            j += 1
            if j < end and tokens[j].text == "(":
                j = pairs.get(j, end) + 1
            if j >= end or tokens[j].text.upper() != "AS":
                break
            j += 1
            if j < end and tokens[j].text.upper() == "NOT":
                j += 1
            if j < end and tokens[j].text.upper() == "MATERIALIZED":
                j += 1
            if j >= end or tokens[j].text != "(" or j not in pairs:
                break
            closing = pairs[j]
            definitions.append((name, j if recursive else closing + 1, end))
            j = closing + 1
            if j >= end or tokens[j].text != ",":
                break
            j += 1
        ranges.extend(definitions)
    return ranges


def _call(expression: str) -> tuple[str, list[Any], dict[str, Any]]:
    """Parse literal call syntax, with no eval, attribute access, or Jinja runtime."""
    try:
        node = ast.parse(expression.strip(), mode="eval").body
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            raise ValueError
        if node.func.id not in {"ref", "source", "config"}:
            raise ValueError
        if any(keyword.arg is None for keyword in node.keywords):
            raise ValueError
        def literal(item):
            if isinstance(item, ast.Name) and item.id in {"true", "false", "none"}:
                return {"true": True, "false": False, "none": None}[item.id]
            if isinstance(item, ast.List):
                return [literal(child) for child in item.elts]
            if isinstance(item, ast.Tuple):
                return tuple(literal(child) for child in item.elts)
            if isinstance(item, ast.Dict):
                return {literal(key): literal(value) for key, value in zip(item.keys, item.values)}
            value = ast.literal_eval(item)
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise ValueError
            return value
        args = [literal(item) for item in node.args]
        kwargs: dict[str, Any] = {item.arg: literal(item.value) for item in node.keywords if item.arg is not None}
        if len(kwargs) != len(node.keywords):
            raise ValueError
        return node.func.id, args, kwargs
    except (SyntaxError, ValueError, TypeError, RecursionError) as exc:
        raise _NeedsCompiled("Advanced/dynamic Jinja requires a compiled artifact.") from exc


def _expression_end(text: str, start: int) -> int:
    """Find the closing }} without mistaking literal strings or dictionaries for it."""
    braces = 0
    for part in _JINJA_PART.finditer(text, start):
        if part[0] == "{":
            braces += 1
        elif part[0] == "}":
            if braces:
                braces -= 1
            elif text.startswith("}}", part.start()):
                return part.start()
            else:
                break
        elif part[0] in {"'", '"'}:
            break  # unterminated quoted literal
    raise _UnclosedExpression("Unbalanced Jinja expression.", run_span=(start - 2, start),
                              run_message="Unclosed dbt expression. Close its quotes, parentheses and }} delimiter.")


def _render_project_template(jinja: str, package: str, variables: dict, overrides: dict | None = None, **relations) -> str:
    def var(name: str, default=_NO_DEFAULT):
        local = variables.get(package, {})
        value = variables.get(name, default)
        if isinstance(local, dict):
            value = local.get(name, value)
        if overrides:
            value = overrides.get(name, value)
        if value is _NO_DEFAULT:
            raise _NeedsCompiled(f"No project value for var({name!r}).",
                                 run_message="Missing dbt variable. Define it under project vars or supply a default to var().")
        if isinstance(value, str) and _JINJA_OPEN.search(value):
            raise _NeedsCompiled(f"var({name!r}) requires dbt to render its value.",
                                 run_message="The dbt variable contains Jinja. Compile the model for the selected target.")
        return value

    def config(*args, **kwargs):
        DbtProject._config_values(args, kwargs)
        return ""

    return render_template(jinja, var=var, config=config, execute=True, **relations)


class DbtProject:
    """A user-opened local project snapshot. Construction performs file reads only."""

    def __init__(self, directory: str | Path, *, dialect: str = "postgres", target: DbtTarget | None = None) -> None:
        if dialect not in {"postgres", "sqlite", "duckdb"}:
            raise DbtError("dbt exchange supports PostgreSQL, SQLite and DuckDB SQL only.")
        self.root = _safe_root(directory)
        self.dialect = dialect
        project_yaml = self._read("dbt_project.yml")
        self.project = _yaml(project_yaml, self.root / "dbt_project.yml")
        vars_file = self._path("vars.yml")
        vars_text = self._read("vars.yml") if vars_file.exists() else None
        _, self._variables = _variable_owner(self.project, _yaml(vars_text, vars_file, allow_empty=True)
                                              if vars_text is not None else None)
        project_name = self.project.get("name")
        if not _literal(project_name):
            raise DbtError("dbt_project.yml needs a literal project name.")
        self.name: str = project_name
        _relative(self.name)
        if "/" in self.name:
            raise DbtError("The dbt project name cannot contain path separators.")
        paths = self.project.get("model-paths", ["models"])
        if not isinstance(paths, list) or not paths:
            raise DbtError("model-paths must be a nonempty list of relative directories.")
        self.model_paths = tuple(self._path(path) for path in paths)
        self.dbt_target = target
        artifact_dir = _artifact_directory(self.project, target)
        self.target = self._path(artifact_dir.as_posix())
        self.models: tuple[str, ...] = ()
        self.yaml_files: dict[Path, dict] = {}
        models = []
        for directory_path in self.model_paths:
            if not directory_path.exists():
                continue
            if not directory_path.is_dir():
                raise DbtError(f"Model path is not a directory: {directory_path}")
            for current, dirs, files in os.walk(directory_path, followlinks=False):
                for child in dirs + files:
                    candidate = Path(current) / child
                    self._path(candidate.relative_to(self.root).as_posix())
                for filename in files:
                    path = Path(current) / filename
                    if path.suffix.lower() == ".sql":
                        models.append(path.relative_to(self.root).as_posix())
                    elif path.suffix.lower() in {".yml", ".yaml"}:
                        self.yaml_files[path] = _yaml(self._read(path.relative_to(self.root).as_posix()), path)
        self.models = tuple(sorted(set(models)))
        self.artifact_issue = ""
        try:
            self.manifest = _load_manifest(artifact_dir, self._path, self.name, target)
        except (DbtError, OSError) as exc:
            if not target:
                raise
            self.artifact_issue = str(exc)
            self.manifest = {}
        self.relations: list[_Relation] = []
        self.nodes: list[dict] = []
        self._ambiguous_sources: set[tuple[str, str]] = set()
        source_mappings = self._index()
        key = (sha256(project_yaml.encode("utf-8")).hexdigest(),
               sha256(vars_text.encode("utf-8")).hexdigest() if vars_text is not None else None,
               self.dialect, self.manifest.get("metadata", {}).get("invocation_id", ""), source_mappings)
        if target:
            key += (str(target.profiles_dir), target.profile, target.name, target.adapter, target.database,
                    artifact_dir.as_posix())
        self.artifact_key = sha256(json.dumps(key).encode("utf-8")).hexdigest()

    def _artifact_help(self) -> str:
        if self.dbt_target:
            hint = self.dbt_target.compile_hint(self.target.relative_to(self.root))
            return f"{self.artifact_issue.rstrip('. ')}. {hint}" if self.artifact_issue else hint
        return "Compile the dbt file for this target and reload its artifacts."

    def _path(self, value: str) -> Path:
        path = self.root / _relative(value)
        current = self.root
        if _linked(current):
            raise DbtError(f"Symlink/junction paths are refused: {current}")
        for part in path.relative_to(self.root).parts:
            current = current / part
            if _linked(current):
                raise DbtError(f"Symlink/junction paths are refused: {current}")
        return path

    def _read(self, value: str) -> str:
        path = self._path(value)
        try:
            limit = _MAX_PROJECT_FILE if path.suffix.lower() in {".yaml", ".yml"} else _MAX_ARTIFACT
            return _read_bytes(path, limit).decode("utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise DbtError(f"Cannot read {path.name}: {exc}") from exc

    def _literal_source_relation(self, source: dict, table: dict) -> str:
        parts = [("database", source["database"])] if source.get("database") is not None else []
        parts += [("schema", source.get("schema", source["name"])),
                  ("identifier", table.get("identifier", table["name"]))]
        if not all(_literal(value) for _, value in parts):
            return ""
        quoting = {}
        for owner in (self.project, source, table):
            policy = owner.get("quoting", {})
            if not isinstance(policy, dict) or any(not isinstance(value, bool) for value in policy.values()):
                raise DbtError("Source quoting must be a mapping of literal booleans.")
            quoting.update(policy)
        rendered = [quote_identifier(value) if quoting.get(label, True) else value for label, value in parts]
        if any(len(relation_parts(value, dialect=self.dialect) or ()) != 1 for value in rendered):
            raise DbtError("An unquoted source identifier is not one SQL identifier; enable quoting or supply a manifest.")
        return ".".join(rendered)

    def _index(self) -> list[tuple[str, ...]]:
        manifest_local = set()
        sources: dict[tuple[str, str], list[_Relation]] = {}
        provenance = []
        for group in ("nodes", "sources"):
            entries = self.manifest.get(group, {})
            if not isinstance(entries, dict):
                raise DbtError(f"manifest.json {group} must be an object.")
            for node in entries.values():
                if not isinstance(node, dict):
                    raise DbtError(f"manifest.json contains an invalid {group} entry.")
                kind = node.get("resource_type", "source" if group == "sources" else "")
                config = node.get("config") or {}
                if not isinstance(config, dict):
                    raise DbtError("Manifest node config must be an object.")
                package, name = node.get("package_name"), node.get("name")
                source_name = node.get("source_name", "")
                if kind == "source" and package == self.name and _literal(source_name) and _literal(name):
                    manifest_local.add((source_name, name))
                    if config.get("enabled") is False:
                        sources.setdefault((source_name, name), []).append(_Relation("source", self.name, name, "", source_name))
                if config.get("enabled") is False:
                    continue
                if kind in {"model", "test", "analysis", "snapshot"}:
                    self.nodes.append(node)
                if kind not in {"model", "seed", "snapshot", "source"}:
                    continue
                if not _literal(package) or not _literal(name):
                    continue
                if kind == "source":
                    if not _literal(source_name):
                        continue
                    source_label = source_name
                else:
                    source_label = source_name if isinstance(source_name, str) else ""
                raw_relation = node.get("relation_name")
                relation = (raw_relation if _literal(raw_relation)
                            and relation_parts(raw_relation, dialect=self.dialect) is not None
                            and config.get("materialized") != "ephemeral" else "")
                database = node.get("database") or ""
                if not isinstance(database, str):
                    raise DbtError("Manifest node database must be a string.")
                item = _Relation("source" if kind == "source" else "ref", package, name, relation,
                                 source_label, node.get("version"), node.get("latest_version"), database)
                if kind == "source":
                    sources.setdefault((source_label, name), []).append(item)
                elif relation:
                    self.relations.append(item)
        authored, disabled = set(), set()
        for path, data in self.yaml_files.items():
            for source in self._entries(data, "sources"):
                source_name = source.get("name")
                for table in self._entries(source, "tables"):
                    name = table.get("name")
                    if not _literal(source_name) or not _literal(name):
                        continue
                    enabled = True
                    for owner in (source, table):
                        source_config = owner.get("config", {})
                        if not isinstance(source_config, dict):
                            raise DbtError("Source config must be a mapping.")
                        enabled = source_config.get("enabled", owner.get("enabled", enabled))
                    key = (source_name, name)
                    if enabled is False:
                        disabled.add(key)
                        continue
                    if key in authored:
                        self._ambiguous_sources.add(key)
                    authored.add(key)
                    relative = path.relative_to(self.root).as_posix()
                    try:
                        relation = self._literal_source_relation(source, table) if enabled is True else ""
                    except DbtError:
                        if key not in manifest_local:
                            raise
                        relation = ""  # The compiled relation is authoritative for this package.
                    provenance.append((relative, self.name, source_name, name, relation))
                    if key not in manifest_local:
                        # Even a dynamic local declaration shadows dependencies.
                        sources.setdefault(key, []).append(_Relation("source", self.name, name, relation, source_name))

        # source() has no package argument. Keep exactly the declarations its
        # unqualified call can reach, including for SQL-to-dbt conversion.
        for key, candidates in sources.items():
            local = [item for item in candidates if item.package == self.name]
            if key in disabled and key not in authored:
                matches = [item for item in candidates if item.package != self.name]
                if not matches:
                    continue
            else:
                matches = local or candidates
            if len(matches) != 1 or key in self._ambiguous_sources:
                self._ambiguous_sources.add(key)
                continue
            item = matches[0]
            if item.relation:
                self.relations.append(item)
            provenance.append(("", item.package, item.source, item.name, item.relation, item.database))
        return sorted(provenance)

    @staticmethod
    def _entries(data: dict, key: str) -> list[dict]:
        entries = data.get(key, [])
        if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
            raise DbtError(f"YAML {key} must be a list of mappings.")
        return entries

    def _model_metadata(self, name: str) -> tuple[Path | None, dict]:
        matches = [(path, item) for path, data in self.yaml_files.items()
                   for item in self._entries(data, "models") if item.get("name") == name]
        if len(matches) > 1:
            raise DbtError(f"Model {name!r} is described in multiple YAML files; resolve the ambiguity first.")
        return matches[0] if matches else (None, {})

    def render_query(self, jinja: str, *, database: str, path: str = "",
                     edits: list[tuple[int, int, int]] | None = None) -> str:
        """Optionally record (authored start, end, rendered length) for editor diagnostics."""
        sql, _ = self.preview_query(jinja, database=database, path=path, edits=edits)
        return sql

    def preview_query(self, jinja: str, *, database: str, path: str = "",
                      compiled_only: bool = False, edits: list[tuple[int, int, int]] | None = None) -> tuple[str, bool]:
        """Return native SQL and whether literal conversion can preserve the template."""
        if edits is not None:
            edits.clear()
        if compiled_only:
            sql = self._compiled_for_model(path, jinja, database)
            if sql is None:
                raise DbtCompileRequired("No current compiled SQL for this model", self._artifact_help())
            reversible = False
            if edits is not None:
                edits.append((0, len(jinja), len(sql)))
        else:
            try:
                sql = self._simple_import(jinja, {}, database=database, edits=edits)
            except _NeedsCompiled as first_error:
                sql = self._render_advanced(jinja, database, path, first_error)
                if edits is not None:
                    edits[:] = [(0, len(jinja), len(sql))]  # No origin map from Jinja or compiled artifacts.
                reversible = False
            else:
                reversible = has_query_jinja(jinja, dialect=self.dialect)
        if has_query_jinja(sql, dialect=self.dialect):
            message = "The rendered SQL still contains Jinja outside of SQL strings or comments."
            raise DbtError(message, run_message=message)
        self._query_tokens(sql, edits=edits)
        return sql, reversible

    def _render_advanced(self, jinja: str, database: str, path: str, first_error: _NeedsCompiled) -> str:
        run_message = ""
        run_span = None
        line_only = False
        try:
            return _render_project_template(
                jinja, self.name, self._variables,
                ref=lambda *args, **kwargs: self._resolve("ref", args, kwargs, database=database),
                source=lambda *args, **kwargs: self._resolve("source", args, kwargs, database=database),
            )
        except TemplateSyntaxError as exc:
            reason = f"Invalid Jinja syntax at template line {exc.lineno}."
            run_message = (f"Invalid dbt Jinja syntax at template line {exc.lineno}. "
                           "Check expression delimiters, arguments and closing block tags.")
            if isinstance(first_error, _UnclosedExpression):
                run_message, run_span = first_error.run_message, first_error.run_span
            else:
                run_span, exact = syntax_span(jinja, exc)
                line_only = run_span is not None and not exact
        except _NeedsCompiled as exc:
            reason, run_message = str(exc), exc.run_message
            if run_message and exc.args == first_error.args:
                run_span = first_error.run_span  # Both literal conversion and the evaluator identified the same call.
        except TemplateError as exc:
            reason = str(exc)
        except DbtError:
            raise
        except (ArithmeticError, LookupError, RecursionError, TypeError, ValueError) as exc:
            reason = f"Jinja evaluation failed ({type(exc).__name__})."
        compiled = self._compiled_for_model(path, jinja, database)
        if compiled is not None:
            return compiled
        error = DbtCompileRequired(reason, self._artifact_help(), run_message=run_message, run_span=run_span)
        error.line_only = line_only
        raise error

    def _compiled_for_model(self, path: str, raw: str, database: str) -> str | None:
        if not path:
            return None
        self._path(path)
        return self._compiled(path, raw, self._node_for_path(path), database=database)

    def query_views(self, document: str, *, database: str, schema: str = "") -> tuple[str, str]:
        """Render to SQL first, then normalize every convertible relation for dbt."""
        if _JINJA_OPEN.search(document):
            if not has_query_jinja(document, dialect=self.dialect):
                raise DbtError("Jinja markers only inside SQL comments or quoted text are ambiguous; escape literal markers before toggling.")
            templates = []
            sql = self._simple_import(document, {}, database=database, templates=templates)
            jinja = self._convert_to_dbt(sql, database, schema, templates)
        else:
            sql = document
            jinja = self.to_dbt(sql, database=database, schema=schema)
        if jinja != sql:
            # A unique physical mapping may still emit a call shared by two relations.
            self.render_query(jinja, database=database)
        return sql, jinja

    def _query_tokens(self, sql: str, *, edits: list[tuple[int, int, int]] | None = None) -> tuple[Token, ...]:
        try:
            tokens = tuple(token for token in lex_sql(sql, dialect=self.dialect)
                           if token.kind not in {"whitespace", "comment"})
            statements = split_statements(sql, dialect=self.dialect)
        except SqlError as exc:
            span = copied_span(exc.span, edits) if edits is not None and exc.span is not None else None
            error = DbtError(str(exc), run_message=str(exc), run_span=span)
            if span is None and exc.span is not None and edits is not None:
                error.expanded_location = line_column(sql, exc.span[0])
            raise error from None
        if len(statements) != 1 or not tokens or tokens[0].text.upper() not in {"SELECT", "WITH", "VALUES", "TABLE"}:
            message = "Use one native SELECT/WITH/VALUES/TABLE query, not a script or DDL statement."
            raise DbtError(message, run_message=message)
        return tokens

    def to_dbt(self, sql: str, *, database: str = "", schema: str = "") -> str:
        return self._convert_to_dbt(sql, database, schema, [])

    def _convert_to_dbt(self, sql: str, database: str, schema: str,
                        templates: list[tuple[int, int, str]]) -> str:
        tokens = self._query_tokens(sql)
        if _JINJA_OPEN.search(sql):
            raise DbtError("Cannot normalize template markers inside native SQL. Use literal dbt calls or remove the markers.")
        ctes = _cte_ranges(tokens, self.dialect)
        replacements = []
        sites = set(_relation_sites(tokens, dialect=self.dialect))
        authored = {(start, end): template for start, end, template in templates if start != end}
        # PostgreSQL/DuckDB TABLE query shorthand has no FROM keyword.
        for index, token in enumerate(tokens[:-1]):
            if token.kind == "word" and token.text.upper() == "TABLE" and (
                index == 0 or tokens[index - 1].text.upper() in {"(", "UNION", "INTERSECT", "EXCEPT", "ALL"}
            ):
                sites.add(index + 1)

        def in_database(parts: tuple[str, ...]) -> tuple[str, ...]:
            # PostgreSQL's schema.table and current_database.schema.table are the same relation.
            if self.dialect == "postgres" and database and len(parts) == 2:
                return (database, *parts)
            return parts

        for start in sorted(sites):
            end = _relation_end(tokens, start)
            if end < len(tokens) and tokens[end].text == "(":
                continue  # native table-valued functions are not dbt relations
            raw = sql[tokens[start].start:tokens[end - 1].end]
            parts = relation_parts(raw, dialect=self.dialect)
            if parts is None:
                continue
            if (tokens[start].start, tokens[end - 1].end) in authored:
                continue  # Keep the user's exact package/version and call spelling.
            if len(parts) == 1 and any(name == parts[0] and low <= start < high for name, low, high in ctes):
                continue
            if self.dialect == "postgres" and len(parts) == 1 and schema:
                parts = (schema, *parts)
            parts = in_database(parts)
            if self.dialect == "postgres" and database and len(parts) == 3 and parts[0] != database:
                raise DbtError(f"{raw!r} belongs to another database; choose this project's PostgreSQL target.")
            matches = [item for item in self.relations
                       if in_database(relation_parts(item.relation, dialect=self.dialect) or ()) == parts
                       and not (self.dialect == "postgres" and item.database and
                                item.database != (parts[0] if len(parts) == 3 else database))]
            expressions = {item.expression() for item in matches}
            if len(expressions) != 1:
                reason = "Ambiguous" if expressions else "No authoritative"
                hint = self._artifact_help() if self.dbt_target else "Refresh artifacts outside DataPug."
                raise DbtError(f"{reason} dbt mapping for {raw!r}. Use the exact manifest relation_name or a literal YAML source. {hint}")
            # Preserve comments embedded between qualified identifier components.
            comments = [token.text for token in lex_sql(raw, dialect=self.dialect) if token.kind == "comment"]
            suffix = "".join(" " + comment + ("\n" if comment.startswith("--") else " ") for comment in comments)
            replacements.append((tokens[start].start, tokens[end - 1].end, expressions.pop() + suffix))
        if any(low < end and start < high for start, end, _ in replacements for low, high, _ in templates):
            raise DbtError("A template overlaps a native relation name; separate them before converting.")
        if templates:
            # Several config() calls can share one SQL offset. Keep their authored order.
            calls: dict[int, list[str]] = {}
            for start, end, template in templates:
                if start == end:
                    calls.setdefault(start, []).append(template)
                else:
                    replacements.append((start, end, template))
            replacements.extend((start, start, "".join(group)) for start, group in calls.items())
        for start, end, replacement in sorted(replacements, reverse=True):
            sql = sql[:start] + replacement + sql[end:]
        return sql

    def config_calls(self, jinja: str, *, database: str = "") -> tuple[str, ...]:
        templates = []
        self._simple_import(jinja, {}, database=database, templates=templates)
        return tuple(template for start, end, template in templates if start == end)

    def relation_call_at(self, sql: str, offset: int, *, database: str = "", schema: str = "") -> str | None:
        """Map a native relation click using the same scope and authority as conversion."""
        tokens = self._query_tokens(sql)
        ctes = _cte_ranges(tokens, self.dialect)
        sites = set(_relation_sites(tokens, dialect=self.dialect))
        if tokens[0].text.upper() == "TABLE" and len(tokens) > 1:
            sites.add(1)
        for start in sites:
            end = _relation_end(tokens, start)
            if not tokens[start].start <= offset < tokens[end - 1].end:
                continue
            if end < len(tokens) and tokens[end].text == "(":
                return None
            relation = sql[tokens[start].start:tokens[end - 1].end]
            parts = relation_parts(relation, dialect=self.dialect)
            if parts and len(parts) == 1 and any(name == parts[0] and low <= start < high for name, low, high in ctes):
                return None
            call = self.to_dbt("SELECT * FROM " + relation, database=database, schema=schema).removeprefix("SELECT * FROM ")
            return call if call.startswith("{{") else None
        return None

    def _resolve(self, kind: str, args: Sequence[Any], kwargs: dict, *, database: str = "") -> str:
        if kind == "source":
            if len(args) != 2 or kwargs or not all(isinstance(arg, str) for arg in args):
                message = "source() requires two literal names."
                raise DbtError(message, run_message=message)
            if tuple(args) in self._ambiguous_sources:
                raise DbtError(f"Ambiguous source{tuple(args)!r}; resolve the duplicate declarations.",
                               run_message="Ambiguous dbt source. Resolve duplicate source and table declarations.")
            matches = [item for item in self.relations if item.kind == kind and (item.source, item.name) == tuple(args)]
        else:
            if len(args) not in {1, 2} or not all(isinstance(arg, str) for arg in args) or set(kwargs) - {"v", "version"} or len(kwargs) > 1:
                message = "ref() requires literal model/package names and optional version=."
                raise DbtError(message, run_message=message)
            package, name = (self.name, args[0]) if len(args) == 1 else args
            version = kwargs.get("version", kwargs.get("v"))
            matches = [item for item in self.relations if item.kind == kind and item.package == package and item.name == name
                       and (item.version == version if version is not None else
                            item.version is None or item.version == item.latest_version)]
        values = {item.relation for item in matches}
        if len(values) != 1:
            call = f"{kind}({', '.join(map(repr, args))})"
            if not values:
                raise _NeedsCompiled(f"No compiled relation for {call} on this dbt target.", run_message=(
                    "Unresolved dbt source(). Check the source and table in the project's YAML or target manifest."
                    if kind == "source" else "Unresolved dbt ref(). Check the model, package and version, then compile for this target."))
            raise DbtError(f"{call} maps to multiple SQL relations in the selected artifacts.",
                           run_message=f"Ambiguous dbt {kind}(). Check the selected target and resolve duplicate relations.")
        relation = values.pop()
        if self.dialect == "postgres":
            parts = relation_parts(relation, dialect=self.dialect)
            qualified_database = parts[0] if parts and len(parts) == 3 else ""
            if any(item.database and item.database != (qualified_database or database) for item in matches):
                raise DbtError(f"Cannot verify {relation!r} in this database; it belongs to another database or its target is unknown.",
                               run_message="The dbt relation does not match the active database. Check the dbt target and connection.")
            if database and qualified_database and qualified_database != database:
                raise DbtError(f"{relation!r} belongs to another database; refresh the project's target manifest.",
                               run_message="The dbt relation belongs to another database. Check the dbt target and connection.")
        return relation

    def _node_for_path(self, path: str) -> dict | None:
        def _norm(raw: object) -> str:
            if not isinstance(raw, str) or not raw:
                return ""
            cleaned = raw.replace("\\", "/")
            if cleaned.startswith("/") or ":" in cleaned:
                return cleaned
            parts = PurePosixPath(cleaned).parts
            if not parts or any(part == ".." for part in parts):
                return cleaned
            return "/".join(parts)

        nodes = [node for node in self.nodes if node.get("package_name") == self.name
                 and _norm(node.get("original_file_path", "")) == path]
        if not nodes and os.name == "nt":
            norm_path = os.path.normcase(path)
            nodes = [node for node in self.nodes if node.get("package_name") == self.name
                     and os.path.normcase(_norm(node.get("original_file_path", ""))) == norm_path]
        if len(nodes) > 1:
            raise DbtError("Multiple manifest nodes use this file; select an unambiguous dbt query.")
        return nodes[0] if nodes else None

    @staticmethod
    def _artifact_input(text: str) -> str:
        # dbt strips outer whitespace and normalizes file newlines when reading SQL.
        return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()

    def _check_config_age(self, artifact: Path, label: str) -> None:
        timestamp = artifact.stat().st_mtime_ns
        for config in ("dbt_project.yml", "vars.yml"):
            path = self._path(config)
            if path.exists() and timestamp < path.stat().st_mtime_ns:
                raise DbtCompileRequired(f"{label} predates {config}", self._artifact_help())

    def _compiled(self, path: str, raw: str, node: dict | None, *, database: str = "") -> str | None:
        if node is not None:
            recorded = node.get("raw_code", node.get("raw_sql"))
            if isinstance(recorded, str) and self._artifact_input(recorded) != self._artifact_input(raw):
                raise DbtCompileRequired("The manifest is stale for this draft", self._artifact_help())
            if self.dialect == "postgres" and database:
                relation = node.get("relation_name")
                parts = relation_parts(relation, dialect=self.dialect) if isinstance(relation, str) else None
                artifact_db = node.get("database") or (parts[0] if parts and len(parts) == 3 else "")
                if artifact_db and artifact_db != database:
                    raise DbtError("The compiled artifact belongs to another database; refresh the project's target manifest.")
            compiled = node.get("compiled_code", node.get("compiled_sql"))
            if isinstance(recorded, str) and isinstance(compiled, str) and compiled.strip():
                manifest = self._path((self.target / "manifest.json").relative_to(self.root).as_posix())
                self._check_config_age(manifest, "The manifest")
                return compiled
        if self.dbt_target:
            # A standalone compiled file carries no invocation or target provenance.
            return None
        artifact = self.target / "compiled" / self.name / _relative(path)
        artifact = self._path(artifact.relative_to(self.root).as_posix())
        if artifact.is_file():
            model_path = self._path(path)
            if not model_path.is_file() or self._artifact_input(self._read(path)) != self._artifact_input(raw):
                raise DbtCompileRequired("The compiled SQL file does not match the current draft", self._artifact_help())
            if artifact.stat().st_mtime_ns < model_path.stat().st_mtime_ns:
                raise DbtCompileRequired("The compiled SQL file predates this dbt file", self._artifact_help())
            self._check_config_age(artifact, "The compiled SQL file")
            return self._read(artifact.relative_to(self.root).as_posix())
        return None

    def _project_config(self, path: str, name: str) -> dict:
        config = {}
        tree = self.project.get("models", {})
        relative = self._path(path)
        directory = next(root for root in self.model_paths if relative.is_relative_to(root))
        levels = [self.name, *relative.relative_to(directory).parts[:-1], name]
        for level in [*levels, None]:
            if not isinstance(tree, dict):
                raise DbtError("Project model configuration must be a mapping.")
            for key, value in tree.items():
                if isinstance(key, str) and key.startswith("+"):
                    config[key[1:]] = value
                elif key in {"materialized", "tags", "enabled", "alias", "schema", "database"} and not isinstance(value, dict):
                    config[key] = value
            if level is not None:
                tree = tree.get(level, {})
        return config

    def import_model(self, path: str) -> ImportedModel:
        candidate = self._path(path)
        if path not in self.models:
            raise DbtError("Select a .sql model within the configured model-paths.")
        raw = self._read(path)
        node = self._node_for_path(path)
        name = node.get("name", candidate.stem) if node else candidate.stem
        _, metadata = self._model_metadata(name)
        config = dict(node.get("config", {})) if node else self._project_config(path, name)
        yaml_config = metadata.get("config", {})
        if not isinstance(yaml_config, dict):
            raise DbtError("Model YAML config must be a mapping.")
        if node is None:
            config.update(yaml_config)
        try:
            sql = self._simple_import(raw, config)
            used_compiled = False
        except _NeedsCompiled as exc:
            sql = self._compiled(path, raw, node)
            if sql is None:
                if self.dbt_target:
                    raise DbtError(f"{exc} {self._artifact_help()}") from exc
                raise DbtError(f"{exc} No compiled artifact found in manifest.json or target/compiled/<project>/{path}.") from exc
            if any(marker in sql for marker in ("{{", "{%", "{#")):
                raise DbtError("The compiled artifact still contains Jinja; regenerate it outside DataPug.")
            used_compiled = True
        return ImportedModel(sql, name, str(config.get("materialized", "view")),
                             str(metadata.get("description", node.get("description", "") if node else "")),
                             config, used_compiled)

    @staticmethod
    def _config_values(args: list | tuple, kwargs: dict) -> dict:
        if args:
            if len(args) != 1 or not isinstance(args[0], dict) or kwargs:
                raise DbtError("config() requires keyword arguments or one dictionary.")
            kwargs = args[0]
        if any(not isinstance(key, str) for key in kwargs):
            raise DbtError("config() keys must be strings.")
        return kwargs

    def _simple_import(self, raw: str, config: dict, *, database: str = "",
                       templates: list[tuple[int, int, str]] | None = None,
                       edits: list[tuple[int, int, int]] | None = None) -> str:
        result = []
        offset = 0
        rendered_size = 0
        while match := _JINJA_OPEN.search(raw, offset):
            start = match.end()
            if match[0] != "{{" or raw.startswith("-", start):
                raise _NeedsCompiled("Jinja blocks, comments and whitespace controls require rendering.")
            end = _expression_end(raw, start)
            if raw[end - 1] == "-":
                raise _NeedsCompiled("Jinja whitespace controls require rendering.")
            kind, args, kwargs = _call(raw[start:end])
            try:
                if kind == "config":
                    config.update(self._config_values(args, kwargs))
                    replacement = ""
                else:
                    replacement = self._resolve(kind, args, kwargs, database=database)
            except DbtError as exc:
                exc.run_span = (match.start(), end + 2)
                if kind == "config":
                    exc.run_message = "Invalid dbt config(). Use keyword arguments or one dictionary with string keys."
                raise
            if edits is not None:
                edits.append((match.start(), end + 2, len(replacement)))
            rendered_size += match.start() - offset
            if templates is not None:
                templates.append((rendered_size, rendered_size + len(replacement), raw[match.start():end + 2]))
            rendered_size += len(replacement)
            result.extend((raw[offset:match.start()], replacement))
            offset = end + 2
        result.append(raw[offset:])
        return "".join(result)

