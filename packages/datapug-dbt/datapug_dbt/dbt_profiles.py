"""Discover dbt targets and read selected PostgreSQL outputs without rendering Jinja or retaining credentials."""
from __future__ import annotations

import ntpath
import os
import re
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Mapping

from datapug_dbt.dbt import DbtError, _literal, _yaml
from datapug.source_keys import POSTGRES_FIELDS

_PROFILE_LIMIT = 1024 * 1024
_TARGET_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
# Only keys that cannot silently alter PostgreSQL database/schema/role identity.
# Keys such as `role` and `search_path` remain excluded because they change effective
# session privileges or schema resolution relative to the native connection.
_NATIVE_KEYS = {*POSTGRES_FIELDS, "type", "dbname", "pass", "password", "threads"}
_ROUTE_KEYS = _NATIVE_KEYS | {
    "sslcert", "sslkey", "sslrootcert", "sslcrl",
    "connect_timeout", "retries", "keepalives", "keepalives_idle", "keepalives_interval",
    "keepalives_count", "application_name",
}
_ROUTE_OVERRIDES = ("PGHOSTADDR", "PGOPTIONS", "PGSERVICE")
# Unlike a comparison with a live session, a new connection must not silently
# discard transport settings or inherit a different TLS policy from libpq.
_NATIVE_OVERRIDES = _ROUTE_OVERRIDES + (
    "PGSERVICEFILE", "PGTARGETSESSIONATTRS", "PGLOADBALANCEHOSTS", "PGREQUIREPEER",
    "PGREQUIRESSL", "PGSSLCERT", "PGSSLKEY", "PGSSLROOTCERT", "PGSSLCRL", "PGSSLCRLDIR",
    "PGSSLCERTMODE", "PGSSLNEGOTIATION", "PGGSSENCMODE", "PGCHANNELBINDING",
)
_SSL_MODES = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
_INT_TUNING_KEYS = frozenset({
    "port", "threads", "connect_timeout", "retries",
    "keepalives", "keepalives_idle", "keepalives_interval", "keepalives_count",
})
_ENV_VAR_EXPR = re.compile(
    r"^\{\{\s*env_var\(\s*"
    r"(?P<q1>['\"])(?P<name>[A-Za-z_][A-Za-z0-9_]{0,127})(?P=q1)"
    r"(?:\s*,\s*(?:(?P<q2>['\"])(?P<default_str>[^'\"{}\\\r\n]{0,256})(?P=q2)|(?P<default_int>0|[1-9][0-9]{0,5})))?"
    r"\s*\)\s*(?P<int_filter>\|\s*int\s*)?\}\}$"
)
_SECRET_VAR_MARKERS = ("PASS", "PWD", "SECRET", "TOKEN", "API_KEY", "APIKEY", "PRIVATE_KEY", "ACCESS_KEY", "CREDENTIAL")
_PASSWORD_ENV_REF = re.compile(r"\benv_var\s*\(\s*['\"]([A-Za-z_][A-Za-z0-9_]{0,127})['\"]")


def _parse_env_var(value: str, *, allow_int_filter: bool = False) -> tuple[str, str | None] | None:
    """Strictly parse a standalone {{ env_var('NAME'[, 'default']) [| int] }} without Jinja eval."""
    # Outside whitespace and backslash escapes in a default can change the
    # rendered string. Do not guess what Jinja would have produced.
    match = _ENV_VAR_EXPR.fullmatch(value)
    if match is None:
        return None
    if not allow_int_filter and (match.group("int_filter") or match.group("default_int")):
        return None
    name = match.group("name")
    default = match.group("default_str")
    if default is None:
        default = match.group("default_int")
    return name, default


def _is_secret_env_name(name: str) -> bool:
    upper = name.upper()
    return any(tok in upper for tok in _SECRET_VAR_MARKERS)


def _password_variables(out: dict) -> set[str]:
    # An otherwise innocuously named variable used as a password isn't public.
    # Include references in expressions we refuse to evaluate for manual auth.
    return {match[1].upper() for key in ("password", "pass") if isinstance(value := out.get(key), str)
            for match in _PASSWORD_ENV_REF.finditer(value)}


def _public_text(out: dict, key: str, value: object) -> str:
    """Keep YAML aliases of password scalars and credential-bearing DSNs out of public metadata."""
    if not _literal(value) or not value.isprintable() or "{" in value or "}" in value or "DBT_ENV_SECRET_" in value:
        return ""
    if value is out.get("password") or value is out.get("pass") or "://" in value:
        return ""
    if key in ("host", "dbname", "database") and "=" in value:
        return ""
    if key == "host" and ("," in value or "@" in value and not value.startswith("@")):
        return ""
    return value


def _env_lookup(env: Mapping[str, str], name: str) -> tuple[str | None, bool]:
    """Match dbt Core's env_var lookup: presence-based (empty string stays empty) and case-insensitive on Windows."""
    if name in env:
        return env[name], True
    if os.name == "nt":
        folded = name.upper()
        # Iterating items() would fetch every secret from a lazy Mapping.
        for key in env:
            if key.upper() == folded:
                return env[key], True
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
    password_env: str = field(default="", repr=False)

    @property
    def missing_password_env(self) -> str:
        # An explicitly empty password can be intentional (e.g. local peer auth).
        return self.password_env if self.password_env and self.password_env not in os.environ else ""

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


def _postgres_output(target: DbtTarget) -> tuple[dict, tuple[int, ...]]:
    """Parse the very bytes checked against the selection, never a second read."""
    if target.adapter != "postgres":
        raise DbtError("The selected dbt adapter is not PostgreSQL.")
    path = target.profiles_dir / "profiles.yml"
    try:
        stamp = _profile_stamp(path)
        data = _profile_bytes(path)
        if sha256(data).digest() != target.profile_revision or _profile_stamp(path) != stamp:
            raise DbtError("profiles.yml changed on disk since target resolution.")
        out = _yaml(data.decode("utf-8-sig"), path)[target.profile]["outputs"][target.name]
    except DbtError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        raise DbtError("Could not inspect profiles.yml for the selected target.") from None
    if not isinstance(out, dict) or out.get("type") != "postgres":
        raise DbtError("Target output is not a valid PostgreSQL mapping.")
    if "database" in out and "dbname" in out:
        raise DbtError("Profile output specifies both 'database' and 'dbname'.")
    if "password" in out and "pass" in out:
        raise DbtError("Profile output specifies both 'password' and 'pass'.")
    return out, stamp


def postgres_password_hint(target: DbtTarget) -> str:
    """Describe the selected auth source without looking up any environment values."""
    out, _ = _postgres_output(target)
    raw = out.get("password", out.get("pass"))
    if raw is None or raw == "":
        return "missing password"
    if _literal(raw):
        return "literal password"
    if isinstance(raw, str) and (parsed := _parse_env_var(raw)) is not None:
        return f"env var {parsed[0]}" + (" (literal fallback)" if parsed[1] else "")
    return "unsupported password expression (enter manually)"


def postgres_password(target: DbtTarget, env: Mapping[str, str]) -> str:
    """Resolve auth only for an explicit, trusted connect action. Never cache the result."""
    out, _ = _postgres_output(target)
    raw = out.get("password", out.get("pass"))
    if raw is None or raw == "":
        raise DbtError("Missing PostgreSQL password. Enter it manually.")
    if _literal(raw):
        return raw
    parsed = _parse_env_var(raw) if isinstance(raw, str) else None
    if parsed is None:
        raise DbtError("Unsupported PostgreSQL password expression. Enter the password manually.")
    name, default = parsed
    try:
        value, found = _env_lookup(env, name)
    except (OSError, RuntimeError, ValueError, TypeError, LookupError):
        raise DbtError("Cannot read the PostgreSQL password environment variable.") from None
    if not found:
        value = default
    if not isinstance(value, str) or not value or "\x00" in value:
        raise DbtError(f"Password environment variable {name} is missing, empty or invalid. Enter the password manually.")
    return value


def _resolve_postgres_route(
    target: DbtTarget, env: Mapping[str, str], *, native: bool = False,
) -> tuple[PostgresRoute | None, str, tuple[str, ...]]:
    """Native connect can prompt for auth, but cannot ignore dbt-only connection options."""
    try:
        out, stamp = _postgres_output(target)
    except DbtError as exc:
        return None, str(exc), ()
    try:
        unsupported = out.keys() - (_NATIVE_KEYS if native else _ROUTE_KEYS)
        if unsupported:
            # Arbitrary YAML keys, like values, may contain credentials or Jinja.
            known = unsupported & (_ROUTE_KEYS | {"role", "search_path", "options"})
            label = ", ".join(sorted(known)) if known else "unknown option"
            return None, f"Unsupported PostgreSQL profile key(s): {label}.", ()
        private_vars = _password_variables(out)
        for key in _NATIVE_OVERRIDES if native else _ROUTE_OVERRIDES:
            if key in private_vars or _env_lookup(env, key)[0]:
                return None, f"Environment override {key} prevents strict destination verification.", ()
        if native:
            for key, variable, default in (("sslmode", "PGSSLMODE", "prefer"), ("port", "PGPORT", "5432")):
                if key not in out and (variable in private_vars or _env_lookup(env, variable)[0] not in (None, "", default)):
                    return None, f"Set {key} explicitly in profiles.yml rather than relying on {variable}.", ()

        # Validate every field shape before reading any profile-specified variable.
        expressions: dict[str, tuple[str, str | None]] = {}
        for key, value in out.items():
            if key in ("password", "pass"):
                if native or value == "":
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
                if _is_secret_env_name(var_name) or var_name.upper() in private_vars:
                    return None, f"Secret environment variable refused in routing field {key!r}.", ()
                expressions[key] = parsed

        missing_vars: list[str] = []
        empty_vars: list[str] = []

        def resolve(key: str, default: str = "") -> str:
            raw = out.get(key, default)
            if key == "port" and type(raw) is int:
                return str(raw)
            if key in expressions:
                var_name, expr_default = expressions[key]
                env_val, found = _env_lookup(env, var_name)
                if found:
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
            return _public_text(out, key, raw)

        host = resolve("host")
        user = resolve("user")
        db = resolve("database" if "database" in out else "dbname")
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
            return None, "Invalid PostgreSQL port; use 1 to 65535.", ()
        if "sslmode" in out and sslmode not in _SSL_MODES:
            return None, "Invalid or unresolved PostgreSQL sslmode.", ()
        if native:
            # The native driver trims these fields. Never display or key one
            # identity and then silently connect to its trimmed counterpart.
            if any(v != v.strip() for v in (host, db, user, schema)):
                return None, "PostgreSQL routing fields must not have surrounding whitespace.", ()
            if schema.lower().startswith("pg_") or schema.lower() == "information_schema":
                return None, "Select a PostgreSQL user schema.", ()
        return PostgresRoute(host, port, db, user, schema, sslmode, stamp), "", ()
    except (OSError, RuntimeError, ValueError, TypeError, LookupError):
        return None, "Could not inspect profiles.yml for route verification.", ()


def postgres_connection(target: DbtTarget, env: Mapping[str, str]) -> dict[str, str]:
    """Public native workspace identity only. Re-read before connecting after review."""
    route, reason, _ = _resolve_postgres_route(target, env, native=True)
    if route is None:
        raise DbtError(reason)
    return {"host": route.host, "port": route.port, "database": route.database, "user": route.user,
            "schema": route.schema, "sslmode": route.sslmode or "prefer"}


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
    password_env: str = field(repr=False)


@dataclass(frozen=True)
class DbtProfile:
    name: str
    directory: Path
    default: str
    outputs: Mapping[str, _Output]
    revision: bytes = field(repr=False)

    def _selection(self, override: str) -> tuple[str, str]:
        if override:
            return override, "Workspace override"
        for variable in ("DBT_ENGINE_TARGET", "DBT_TARGET"):
            if name := os.environ.get(variable):
                return name, variable
        return self.default, "profiles.yml"

    def target_origin(self, override: str) -> str:
        """The source of the effective target, not the potentially sensitive value."""
        return self._selection(override)[1]

    def select(self, override: str) -> DbtTarget:
        name, origin = self._selection(override)
        if not name:
            raise DbtError("Cannot resolve the default target in profiles.yml. Choose a dbt target explicitly.")
        if name not in self.outputs:
            label = origin if origin.startswith("DBT_") else repr(name)
            raise DbtError(f"Target {label} is not a valid output of profile {self.name!r}.")
        if not _TARGET_NAME.fullmatch(name) or name.endswith(".") or ntpath.isreserved(name):
            raise DbtError(f"Target {name!r} cannot be used as a local artifact directory name.")
        output = self.outputs[name]
        return DbtTarget(self.name, self.directory, name, output.adapter, output.database, self.revision,
                         output.schema, output.password_env)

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

    def _configured_path(self) -> str:
        return self.profiles_path or os.environ.get("DBT_ENGINE_PROFILES_DIR") or os.environ.get("DBT_PROFILES_DIR", "")

    def profiles_directory(self, root: Path) -> Path:
        try:
            configured = self._configured_path()
            if configured:
                path = root / Path(configured).expanduser()
                if os.path.normcase(path.name) == "profiles.yml":
                    path = path.parent
            else:
                path = root if (root / "profiles.yml").exists() else Path.home() / ".dbt"
            return path.resolve()
        except (OSError, RuntimeError, ValueError):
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
            if not path.exists() and not (required or self._configured_path()):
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
            password_env = ""
            if adapter == "postgres":
                password = value.get("password", value.get("pass"))
                parsed = _parse_env_var(password) if isinstance(password, str) else None
                # Keep only the required variable name, never a literal password or fallback.
                password_env = parsed[0] if parsed and parsed[1] is None else ""
                host = _public_text(value, "host", host)
                database = _public_text(value, "dbname", database)
                schema = _public_text(value, "schema", schema)
                if isinstance(port, str):
                    port = _public_text(value, "port", port)
            outputs[key] = _Output(adapter if _literal(adapter) else "", host if _literal(host) else "",
                                   str(port) if type(port) is int or isinstance(port, str) and port.isdecimal() else "",
                                   database if _literal(database) and database.isprintable() else "",
                                   schema if _literal(schema) and schema.isprintable() else "", password_env)
        if not outputs:
            raise DbtError(f"Profile {name!r} has no valid outputs in profiles.yml.")
        default = profile.get("target", "default")
        if isinstance(default, str) and (parsed := _parse_env_var(default)) is not None:
            variable, fallback = parsed
            default = ""
            if not _is_secret_env_name(variable) and not any(
                variable.upper() in _password_variables(entry)
                for entry in entries.values() if isinstance(entry, dict)
            ):
                candidate = os.environ.get(variable, fallback)
                # Never retain or display arbitrary environment text as a target.
                if candidate and candidate in outputs and _TARGET_NAME.fullmatch(candidate):
                    default = candidate
        return DbtProfile(name, directory, default if _literal(default) and default.isprintable() else "", outputs,
                          sha256(content).digest())

    def resolve(self, root: Path, config: dict, *, for_artifacts: bool = False) -> DbtTarget | None:
        profile = self.profile(root, config)
        if profile is None and for_artifacts and "profile" in config:
            raise DbtError("Cannot verify a dbt target. Check dbt_project.yml and Path to dbt Profiles in Workspace Settings.")
        return profile.select(self.override) if profile else None
