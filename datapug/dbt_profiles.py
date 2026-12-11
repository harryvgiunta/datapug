"""Discover dbt target names without rendering profiles or retaining credentials."""
from __future__ import annotations

import ntpath
import os
import re
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Mapping

from datapug.dbt import DbtError, _literal, _yaml

_PROFILE_LIMIT = 1024 * 1024
_TARGET_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
# Only keys that cannot silently alter PostgreSQL database/schema/role identity.
# Keys such as `role` and `search_path` remain excluded because they change effective
# session privileges or schema resolution relative to the native connection.
_ROUTE_KEYS = {
    "type", "host", "port", "user", "pass", "password", "dbname", "database", "schema",
    "threads", "sslmode", "sslcert", "sslkey", "sslrootcert", "sslcrl",
    "connect_timeout", "retries", "keepalives", "keepalives_idle", "keepalives_interval",
    "keepalives_count", "application_name",
}
_INT_TUNING_KEYS = frozenset({
    "port", "threads", "connect_timeout", "retries",
    "keepalives", "keepalives_idle", "keepalives_interval", "keepalives_count",
})
_ENV_VAR_EXPR = re.compile(
    r"^\{\{\s*env_var\(\s*"
    r"(?P<q1>['\"])(?P<name>[A-Za-z_][A-Za-z0-9_]{0,127})(?P=q1)"
    r"(?:\s*,\s*(?:(?P<q2>['\"])(?P<default_str>[^'\"{}\r\n]{0,256})(?P=q2)|(?P<default_int>[0-9]{1,6})))?"
    r"\s*\)\s*(?P<int_filter>\|\s*int\s*)?\}\}$"
)
_SECRET_VAR_MARKERS = ("DBT_ENV_SECRET_", "PASSWORD", "PASSWD", "SECRET", "TOKEN", "API_KEY", "APIKEY")


def _parse_env_var(value: str, *, allow_int_filter: bool = False) -> tuple[str, str | None] | None:
    """Strictly parse a standalone {{ env_var('NAME'[, 'default']) [| int] }} without Jinja eval."""
    match = _ENV_VAR_EXPR.fullmatch(value.strip())
    if match is None:
        return None
    if match.group("int_filter") and not allow_int_filter:
        return None
    name = match.group("name")
    default = match.group("default_str")
    if default is None:
        default = match.group("default_int")
    return name, default


def _is_secret_env_name(name: str) -> bool:
    upper = name.upper()
    return upper.startswith("DBT_ENV_SECRET_") or any(tok in upper for tok in _SECRET_VAR_MARKERS)


def _env_lookup(env: Mapping[str, str], name: str) -> tuple[str | None, bool]:
    """Match dbt Core's env_var lookup: presence-based (empty string stays empty) and case-insensitive on Windows."""
    if name in env:
        return env[name], True
    if os.name == "nt":
        folded = name.upper()
        for key, value in env.items():
            if key.upper() == folded:
                return value, True
    return None, False


def route_fingerprint(target: DbtTarget, route: PostgresRoute) -> str:
    """Non-secret SHA-256 digest binding a verified PostgreSQL route to its target identity."""
    payload = "\0".join((
        target.protection_key,
        route.host,
        route.port,
        route.database,
        route.user,
        route.schema,
        route.sslmode,
    ))
    return sha256(payload.encode("utf-8")).hexdigest()


def postgres_profile_output(project: str) -> dict:
    """Wizard-generated environment-based PostgreSQL profile output template."""
    return {"type": "postgres", "host": "{{ env_var('DBT_PG_HOST') }}",
            "port": "{{ env_var('DBT_PG_PORT', '5432') | int }}", "user": "{{ env_var('DBT_PG_USER') }}",
            "password": "{{ env_var('DBT_ENV_SECRET_PG_PASSWORD') }}", "dbname": "{{ env_var('DBT_PG_DATABASE') }}",
            "schema": f"{{{{ env_var('DBT_PG_SCHEMA', 'dbt_{project}') }}}}",
            "sslmode": "{{ env_var('DBT_PG_SSLMODE') }}", "threads": 1}


@dataclass(frozen=True, repr=False)
class PostgresRoute:
    host: str
    port: str
    database: str
    user: str
    schema: str
    sslmode: str
    profile_stamp: tuple


def _profile_bytes(path: Path) -> bytes:
    try:
        if not path.is_file():
            raise DbtError("Choose a directory containing profiles.yml, or the profiles.yml file itself.")
        with path.open("rb") as handle:
            content = handle.read(_PROFILE_LIMIT + 1)
    except (OSError, RuntimeError):
        raise DbtError("Cannot read profiles.yml. Check the Path to dbt Profiles setting.") from None
    if len(content) > _PROFILE_LIMIT:
        raise DbtError("profiles.yml exceeds the profile size limit.")
    return content


@dataclass(frozen=True)
class DbtTarget:
    profile: str
    profiles_dir: Path
    name: str
    adapter: str
    database: str
    profile_revision: bytes = field(repr=False)
    schema: str = ""

    @property
    def destination(self) -> str:
        return (f"{self.profile} / {self.name} · database {self.database or 'unknown'}"
                f" · schema {self.schema or 'unknown'}")

    @property
    def protection_key(self) -> str:
        # Bind a policy to the selected profiles.yml output, not a host or a display label.
        identity = "\0".join((os.path.normcase(str(self.profiles_dir)), self.profile, self.name))
        return sha256(identity.encode("utf-8")).hexdigest()

    def verify_profile(self) -> None:
        if sha256(_profile_bytes(self.profiles_dir / "profiles.yml")).digest() != self.profile_revision:
            raise DbtError("The dbt profile changed before launch. Reopen dbt Run and review its target.")

    def compile_hint(self, directory: Path) -> str:
        return (f"Choose dbt → Actions → Compile Project to refresh {directory.as_posix()} "
                f"for target {self.name!r}.")


def _profile_stamp(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class PostgresRouteDiagnosis:
    """Structured explanation of whether a dbt PostgreSQL target can be safely verified."""

    route: PostgresRoute | None
    reason: str = ""
    missing_env_vars: tuple[str, ...] = ()
    matches_native: bool | None = None
    native_mismatch: str = ""


def _resolve_postgres_route(target: DbtTarget, env: Mapping[str, str]) -> tuple[PostgresRoute | None, str, tuple[str, ...]]:
    """Resolve literal or strictly bounded non-secret env_var fields. Never render Jinja or read passwords."""
    if target.adapter != "postgres":
        return None, f"Adapter {target.adapter or 'unknown'!r} is not PostgreSQL.", ()
    blocked_pg = [key for key in ("PGHOSTADDR", "PGOPTIONS", "PGSERVICE") if _env_lookup(env, key)[0]]
    if blocked_pg:
        return None, f"Environment override {', '.join(blocked_pg)} prevents strict destination verification.", ()
    path = target.profiles_dir / "profiles.yml"
    try:
        stamp = _profile_stamp(path)
        data = _profile_bytes(path)
        if sha256(data).digest() != target.profile_revision or _profile_stamp(path) != stamp:
            return None, "profiles.yml changed on disk since target resolution.", ()
        out = _yaml(data.decode("utf-8-sig"), path)[target.profile]["outputs"][target.name]
        if not isinstance(out, dict) or out.get("type") != "postgres":
            return None, "Target output is not a valid PostgreSQL mapping.", ()
        unsupported_keys = sorted(out.keys() - _ROUTE_KEYS)
        if unsupported_keys:
            return (
                None,
                f"Profile key(s) {', '.join(unsupported_keys)} are not eligible for native read verification.",
                (),
            )
        if "database" in out and "dbname" in out:
            return None, "Profile output specifies both 'database' and 'dbname'.", ()
        if "password" in out and "pass" in out:
            return None, "Profile output specifies both 'password' and 'pass'.", ()

        # Validate every field shape up front without ever evaluating arbitrary Jinja or reading passwords.
        for key, value in out.items():
            if key in ("password", "pass"):
                if value == "":
                    continue
                if type(value) is not str:
                    return None, f"Unsupported {key!r} value type in profiles.yml.", ()
                if not _literal(value) and _parse_env_var(value, allow_int_filter=False) is None:
                    return None, f"Unsupported Jinja expression in {key!r}.", ()
                continue
            if type(value) not in (int, str):
                return None, f"Unsupported value type for {key!r} in profiles.yml.", ()
            if isinstance(value, str) and not _literal(value):
                parsed = _parse_env_var(value, allow_int_filter=(key in _INT_TUNING_KEYS))
                if parsed is None:
                    return None, f"Unsupported Jinja expression in {key!r} (only standalone env_var() is verified).", ()
                var_name, _ = parsed
                if _is_secret_env_name(var_name):
                    return None, f"Secret environment variable {var_name!r} is refused in routing field {key!r}.", ()

        missing_vars: list[str] = []
        empty_vars: list[str] = []

        def resolve(key: str, default: str = "") -> str:
            raw = out.get(key, out.get("database") if key == "dbname" else default)
            if key == "port" and type(raw) is int:
                return str(raw)
            if isinstance(raw, str) and not _literal(raw):
                parsed = _parse_env_var(raw, allow_int_filter=(key == "port"))
                if parsed is None:
                    return ""
                var_name, expr_default = parsed
                if _is_secret_env_name(var_name):
                    return ""
                env_val, found = _env_lookup(env, var_name)
                if found:
                    assert env_val is not None
                    if env_val == "":
                        if var_name not in empty_vars:
                            empty_vars.append(var_name)
                        return ""
                    raw = env_val
                elif expr_default is not None:
                    raw = expr_default
                else:
                    if var_name not in missing_vars:
                        missing_vars.append(var_name)
                    return ""
            return raw if (isinstance(raw, str) and _literal(raw) and raw.isprintable()
                           and "{" not in raw and "}" not in raw and "DBT_ENV_SECRET_" not in raw) else ""

        host = resolve("host")
        user = resolve("user")
        db = resolve("dbname")
        port = resolve("port", "5432")
        schema = resolve("schema") if "schema" in out else ""
        sslmode = resolve("sslmode") if "sslmode" in out else ""

        if empty_vars:
            return (
                None,
                f"Environment variable(s) set to empty string: {', '.join(empty_vars)} "
                "(dbt keeps empty values rather than falling back to defaults).",
                tuple(empty_vars),
            )
        if missing_vars:
            return (
                None,
                f"Unset environment variable(s) in profiles.yml: {', '.join(missing_vars)} "
                "(DataPug does not auto-load .env files; export them before starting DataPug).",
                tuple(missing_vars),
            )
        if not all((host, user, db, schema)):
            missing_fields = [name for name, val in (("host", host), ("user", user), ("dbname", db), ("schema", schema)) if not val]
            return None, f"Missing required PostgreSQL routing field(s): {', '.join(missing_fields)}.", ()
        if not re.fullmatch(r"[1-9][0-9]{0,4}", port) or int(port) > 65535:
            return None, f"Invalid PostgreSQL port value {port!r}.", ()
        if "," in host or "=" in db or "://" in db:
            return None, "Multi-host or URI-style PostgreSQL routing fields are not supported for verification.", ()
        if "sslmode" in out and not sslmode:
            return None, "sslmode could not be resolved.", ()
        return PostgresRoute(host, port, db, user, schema, sslmode, stamp), "", ()
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None, "Could not inspect profiles.yml for route verification.", ()


def postgres_route(target: DbtTarget, env: Mapping[str, str]) -> PostgresRoute | None:
    """Resolve literal or strictly bounded non-secret env_var fields. Never render Jinja or resolve a password."""
    route, _, _ = _resolve_postgres_route(target, env)
    return route


def diagnose_postgres_route(target: DbtTarget, env: Mapping[str, str], source=None) -> PostgresRouteDiagnosis:
    """Return a user-facing verification diagnosis comparing a dbt target with an optional native source."""
    route, reason, missing = _resolve_postgres_route(target, env)
    if route is None:
        return PostgresRouteDiagnosis(None, reason=reason, missing_env_vars=missing)
    if source is None:
        return PostgresRouteDiagnosis(route)
    if getattr(source, "kind", "") != "postgres-live":
        return PostgresRouteDiagnosis(
            route,
            matches_native=False,
            native_mismatch="No live native PostgreSQL connection is active in this workspace.",
        )
    conn = getattr(source, "con", None)
    info = getattr(conn, "info", None) if conn is not None and not getattr(conn, "closed", False) else None
    if info is None:
        return PostgresRouteDiagnosis(
            route,
            matches_native=False,
            native_mismatch="Native PostgreSQL connection is disconnected.",
        )
    mismatches: list[str] = []
    if getattr(info, "host", None) != route.host:
        mismatches.append(f"host ({getattr(info, 'host', '?')} vs {route.host})")
    if str(getattr(info, "port", None)) != route.port:
        mismatches.append(f"port ({getattr(info, 'port', '?')} vs {route.port})")
    if getattr(info, "dbname", None) != route.database:
        mismatches.append(f"database ({getattr(info, 'dbname', '?')} vs {route.database})")
    if getattr(info, "user", None) != route.user:
        mismatches.append(f"user ({getattr(info, 'user', '?')} vs {route.user})")
    if getattr(source, "default_schema", "") != route.schema:
        mismatches.append(f"schema ({getattr(source, 'default_schema', '?')} vs {route.schema})")
    if mismatches:
        return PostgresRouteDiagnosis(
            route,
            matches_native=False,
            native_mismatch="Native PostgreSQL differs from dbt target on: " + ", ".join(mismatches) + ".",
        )
    return PostgresRouteDiagnosis(route, matches_native=True)


def verify_postgres_route(target: DbtTarget | None, route: PostgresRoute | None, source, connection,
                          *, qualified: bool = False) -> None:
    if (target is None or route is None or source.kind != "postgres-live" or source.con is not connection
            or connection is None or getattr(connection, "closed", False) or postgres_route(target, os.environ) != route):
        raise DbtError("Read unavailable: the verified PostgreSQL profile or destination changed or is unknown.")
    info = getattr(connection, "info", None)
    identity = (getattr(info, "host", None), str(getattr(info, "port", None)),
                getattr(info, "dbname", None), getattr(info, "user", None))
    if ((route.host, route.port, route.database, route.user) != identity
            or not qualified and route.schema != source.default_schema):
        raise DbtError("Read unavailable: the native connection must match the verified dbt destination.")


@dataclass(frozen=True)
class _Output:
    adapter: str
    host: str
    port: str
    database: str
    schema: str


@dataclass(frozen=True)
class DbtProfile:
    name: str
    directory: Path
    default: str
    outputs: Mapping[str, _Output]
    revision: bytes = field(repr=False)

    def select(self, override: str) -> DbtTarget:
        name = override or self.default
        if not name:
            raise DbtError("The profile default target is not a literal name. Set a Workspace Default Target Override.")
        if name not in self.outputs:
            raise DbtError(f"Target {name!r} is not a valid output of profile {self.name!r}.")
        if not _TARGET_NAME.fullmatch(name) or name.endswith(".") or ntpath.isreserved(name):
            raise DbtError(f"Target {name!r} cannot be used as a local artifact directory name.")
        output = self.outputs[name]
        return DbtTarget(self.name, self.directory, name, output.adapter, output.database, self.revision, output.schema)

    def suggest(self, source: Mapping) -> str:
        matches = [name for name, output in self.outputs.items()
                   if output.adapter == "postgres" and output.host and output.database and output.port
                   and output.host.casefold() == str(source.get("host", "")).casefold()
                   and output.database == source.get("database") and output.port == str(source.get("port", ""))]
        return matches[0] if len(matches) == 1 else ""


@dataclass(frozen=True)
class DbtTargetSettings:
    profiles_path: str = ""
    override: str = ""

    def profiles_directory(self, root: Path) -> Path:
        try:
            configured = self.profiles_path or os.environ.get("DBT_PROFILES_DIR")
            if configured:
                path = root / Path(configured).expanduser()
                if os.path.normcase(path.name) == "profiles.yml":
                    path = path.parent
            else:
                path = root if (root / "profiles.yml").exists() else Path.home() / ".dbt"
            return path.resolve()
        except (OSError, RuntimeError):
            raise DbtError("Cannot locate profiles.yml. Check the Path to dbt Profiles setting.") from None

    def profile(self, root: Path, config: dict) -> DbtProfile | None:
        name = config.get("profile")
        required = bool(self.profiles_path or self.override)
        if not _literal(name) or not name.isprintable():
            if required:
                raise DbtError("Set a literal profile: name in dbt_project.yml before configuring a dbt target.")
            return None
        try:
            directory = self.profiles_directory(root)
            path = directory / "profiles.yml"
            if not path.exists() and not (required or os.environ.get("DBT_PROFILES_DIR")):
                return None
            content = _profile_bytes(path)
        except (OSError, RuntimeError):
            raise DbtError("Cannot read profiles.yml. Check the Path to dbt Profiles setting.") from None
        try:
            profiles = _yaml(content.decode("utf-8-sig"), path)
        except ValueError:
            # YAML errors can include the full source line, including passwords.
            raise DbtError("Invalid profiles.yml. Check its YAML syntax and duplicate keys.") from None
        profile = profiles.get(name)
        if not isinstance(profile, dict):
            raise DbtError(f"Profile {name!r} from dbt_project.yml was not found in profiles.yml.")
        entries = profile.get("outputs")
        if not isinstance(entries, dict):
            raise DbtError(f"Profile {name!r} must have an outputs mapping in profiles.yml.")
        outputs = {}
        for key, value in entries.items():
            if not _literal(key) or not key.isprintable() or not isinstance(value, dict):
                continue
            adapter, host = value.get("type"), value.get("host")
            if not isinstance(adapter, str) or not adapter.strip():
                continue
            database = value.get("dbname", value.get("database"))
            port = value.get("port", 5432)
            schema = value.get("schema")
            outputs[key] = _Output(adapter if _literal(adapter) else "", host if _literal(host) else "",
                                   str(port) if type(port) is int or isinstance(port, str) and port.isdecimal() else "",
                                   database if _literal(database) and database.isprintable() else "",
                                   schema if _literal(schema) and schema.isprintable() else "")
        if not outputs:
            raise DbtError(f"Profile {name!r} has no valid outputs in profiles.yml.")
        default = profile.get("target", "default")
        return DbtProfile(name, directory, default if _literal(default) and default.isprintable() else "", outputs,
                          sha256(content).digest())

    def resolve(self, root: Path, config: dict, *, for_artifacts: bool = False) -> DbtTarget | None:
        profile = self.profile(root, config)
        if profile is None and for_artifacts and "profile" in config:
            raise DbtError("Cannot verify a dbt target. Check dbt_project.yml and Path to dbt Profiles in Workspace Settings.")
        return profile.select(self.override) if profile else None
