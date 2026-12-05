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
_ROUTE_KEYS = {"type", "host", "port", "user", "pass", "password", "dbname", "database", "schema",
               "threads", "sslmode", "connect_timeout", "retries", "keepalives_idle"}


def postgres_profile_output(project: str) -> dict:
    """The only environment expressions recognized by native evidence reads."""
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


def postgres_route(target: DbtTarget, env: Mapping[str, str]) -> PostgresRoute | None:
    """Resolve only literal or exact wizard fields. Never render Jinja or resolve a password."""
    if target.adapter != "postgres" or any(env.get(key) for key in ("PGHOSTADDR", "PGOPTIONS", "PGSERVICE")):
        return None
    path = target.profiles_dir / "profiles.yml"
    try:
        stamp = _profile_stamp(path)
        data = _profile_bytes(path)
        if sha256(data).digest() != target.profile_revision or _profile_stamp(path) != stamp:
            return None
        out = _yaml(data.decode("utf-8-sig"), path)[target.profile]["outputs"][target.name]
        if not isinstance(out, dict) or out.keys() - _ROUTE_KEYS or out.get("type") != "postgres":
            return None
        if "database" in out and "dbname" in out or "password" in out and "pass" in out:
            return None
        if not _literal(out.get("schema")) and not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", target.profile):
            return None  # A generated schema default contains the wizard's validated project identifier.
        example = postgres_profile_output(target.profile)
        for key, value in out.items():
            if key in ("password", "pass") and value == "":
                continue
            if type(value) not in (int, str):
                return None
            if isinstance(value, str) and not _literal(value) and value != example.get(
                    {"database": "dbname", "pass": "password"}.get(key, key)):
                return None

        def resolve(key: str, variable: str, default: str = "") -> str:
            value = out.get(key, out.get("database") if key == "dbname" else default)
            if value == example[key]:
                value = env.get(variable, default)
            if key == "port" and type(value) is int:
                value = str(value)
            return value if (_literal(value) and value.isprintable() and "{" not in value and "}" not in value
                             and "DBT_ENV_SECRET_" not in value) else ""

        host, user = resolve("host", "DBT_PG_HOST"), resolve("user", "DBT_PG_USER")
        db, port = resolve("dbname", "DBT_PG_DATABASE"), resolve("port", "DBT_PG_PORT", "5432")
        schema = resolve("schema", "DBT_PG_SCHEMA", "dbt_" + target.profile) if "schema" in out else ""
        sslmode = resolve("sslmode", "DBT_PG_SSLMODE")
        if (not all((host, user, db, schema)) or not re.fullmatch(r"[1-9][0-9]{0,4}", port) or int(port) > 65535
                or "," in host or "=" in db or "://" in db or "sslmode" in out and not sslmode):
            return None
        return PostgresRoute(host, port, db, user, schema, sslmode, stamp)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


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
