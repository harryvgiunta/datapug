"""Review and publish private, ordinary dbt profiles from public PostgreSQL settings."""
from __future__ import annotations

import ntpath
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

import yaml

from datapug_dbt.dbt import DbtError, _linked, _yaml
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_profiles import DbtTargetSettings, _PROFILE_LIMIT, _TARGET_NAME


_SECRET = re.compile(r"DBT_ENV_SECRET_[a-zA-Z0-9_]{1,113}")
_CHANGED = "The project or private profile changed. Reopen the profile review."
_UNMANAGED = "Existing profiles.yml is not an unchanged DataPug profile for this project. Edit it manually."


def _text(value: object, label: str) -> None:
    if (not isinstance(value, str) or not value or len(value) > 255 or value != value.strip()
            or not value.isprintable() or any(token in value for token in ("{", "}", "DBT_ENV_SECRET_", "://", "="))):
        raise DbtError(f"Use a literal PostgreSQL {label} without templates or connection strings.")


def _number(value: object, maximum: int, label: str) -> int:
    if type(value) in (int, str) and re.fullmatch(r"[1-9][0-9]{0,4}", str(value)) and int(str(value)) <= maximum:
        return int(str(value))
    raise DbtError(f"{label} must be an integer from 1 to {maximum}.")


@dataclass(frozen=True, repr=False)
class PostgresConnection:
    """Allowlist only. No display name, credential, connection handle or arbitrary options."""

    host: str
    port: int
    database: str
    user: str
    sslmode: str

    @classmethod
    def from_template(cls, template: Mapping) -> PostgresConnection:
        if template.get("kind") != "postgres-live":
            raise DbtError("Choose a native PostgreSQL workspace first.")
        return cls(template.get("host", ""), _number(template.get("port"), 65535, "Port"),
                   template.get("database", ""), template.get("user", ""), template.get("sslmode", ""))

    def __post_init__(self) -> None:
        _text(self.user, "user")
        _text(self.database, "database")
        _text(self.host, "host")
        if "," in self.host or "@" in self.host:
            raise DbtError("Use a single PostgreSQL hostname or address.")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise DbtError("Invalid PostgreSQL port.")
        if self.sslmode not in ("disable", "allow", "prefer", "require", "verify-ca", "verify-full"):
            raise DbtError("Unsupported PostgreSQL SSL mode.")

    def output(self, schema: str, threads: int | str, password_env: str) -> dict:
        if (not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}", schema) or schema.lower().startswith("pg_")
                or schema.lower() == "information_schema" or "DBT_ENV_SECRET_" in schema):
            raise DbtError("Use a non-system build schema: letters, digits and underscores; no leading digit (max 63).")
        if not _SECRET.fullmatch(password_env):
            raise DbtError("Use a DBT_ENV_SECRET_ variable name with letters, digits and underscores (max 128).")
        return {"type": "postgres", "host": self.host, "port": self.port, "user": self.user,
                "password": "{{ env_var('" + password_env + "') }}", "dbname": self.database,
                "schema": schema, "sslmode": self.sslmode, "threads": _number(threads, 64, "Threads")}


def _target(name: str) -> None:
    if (not _TARGET_NAME.fullmatch(name) or name.endswith(".") or ntpath.isreserved(name)
            or "DBT_ENV_SECRET_" in name):
        raise DbtError("Use a safe target name: letters, digits, underscores, dots and hyphens (max 128).")


def _directory(root: Path, storage_path: Path) -> Path:
    key = sha256(os.fsencode(os.path.normcase(root))).hexdigest()[:32]
    directory = storage_path.absolute().parent / "profiles" / key
    if ".." in directory.parts or not str(directory).isprintable():
        raise DbtError("Choose a data directory without traversal or control characters.")
    for part in (*reversed(directory.parents), directory):
        if _linked(part):
            raise DbtError("Linked private profile directories are not allowed.")
    if directory.resolve().is_relative_to(root):
        raise DbtError("Private profiles must be outside the dbt project. Choose a different DataPug data directory.")
    if directory.exists() and os.name != "nt" and directory.stat().st_mode & 0o077:
        raise DbtError("Restrict the private profile directory to its owner before adding an output.")
    return directory


def _read(path: Path) -> bytes:
    if _linked(path):
        raise DbtError("Refusing a linked profiles.yml.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return b""
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DbtError("Refusing a linked or non-regular profiles.yml.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise DbtError(_CHANGED)
        content = handle.read(_PROFILE_LIMIT + 1)
    if not content or len(content) > _PROFILE_LIMIT:
        raise DbtError(_UNMANAGED)
    return content


def _render(directory: Path, profile: str, default: str, outputs: dict) -> bytes:
    data = yaml.safe_dump({profile: {"target": default, "outputs": outputs}}, sort_keys=False).encode()
    # Bind the edit detector to this checkout, including comments and formatting.
    stamp = sha256(directory.name.encode() + data).hexdigest()
    return f"# DataPug PostgreSQL profile v1: {stamp}\n".encode() + data


def _existing(path: Path, content: bytes, name: str) -> tuple[str, dict]:
    if not content:
        return "", {}
    try:
        data = _yaml(content.decode(), path)[name]
        default, outputs = data["target"], data["outputs"]
        if not isinstance(outputs, dict) or default not in outputs:
            raise DbtError(_UNMANAGED)
        # A checksum detects edits, not trust. Only accept the exact output schema
        # we generate, validating the literals and the sole permitted Jinja call.
        for target, entry in outputs.items():
            _target(target)
            connection = PostgresConnection(entry["host"], entry["port"], entry["dbname"], entry["user"], entry["sslmode"])
            env = entry["password"].removeprefix("{{ env_var('").removesuffix("') }}")
            if connection.output(entry["schema"], entry["threads"], env) != entry:
                raise DbtError(_UNMANAGED)
        if _render(path.parent, name, default, outputs) != content:
            raise DbtError(_UNMANAGED)
        return default, outputs
    except (TypeError, ValueError, KeyError, AttributeError, IndexError, yaml.YAMLError):
        raise DbtError(_UNMANAGED) from None


@contextmanager
def _writer(directory: Path):
    """Lock one stable inode across replacements (also between app processes)."""
    lock = directory / "profiles.lock"
    if _linked(lock):
        raise DbtError("Refusing a linked profile lock.")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise DbtError("Refusing an unsafe profile lock.")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise DbtError("Private profile is busy. Retry after the other writer finishes.") from None
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class ManagedProfile:
    root: Path
    project_revision: str
    path: Path
    name: str
    default: str
    targets: tuple[str, ...]
    revision: bytes = field(repr=False)

    @classmethod
    def review(cls, project: DbtFiles, storage_path: Path) -> ManagedProfile:
        name = project.config.get("profile")
        if not isinstance(name, str) or not _TARGET_NAME.fullmatch(name) or name == "config":
            raise DbtError("Set a literal profile name in dbt_project.yml before creating a PostgreSQL profile.")
        path = _directory(project.root, storage_path) / "profiles.yml"
        content = _read(path)
        default, outputs = _existing(path, content, name)
        return cls(project.root, project.config_revision, path, name, default, tuple(outputs), sha256(content).digest())

    def create(self, storage_path: Path, connection: PostgresConnection, *, target: str, schema: str,
               threads: str, password_env: str) -> DbtTargetSettings:
        """Publish only after confirmation. Never rewrite an external file or an existing output."""
        _target(target)
        if target.casefold() in {t.casefold() for t in self.targets}:
            raise DbtError("That target already exists. Choose another name or select the existing target.")
        output = connection.output(schema, threads, password_env)
        project = DbtFiles(self.root)
        directory = _directory(project.root, storage_path)
        if (project.config_revision != self.project_revision or self.name != project.config.get("profile")
                or self.path != directory / "profiles.yml"):
            raise DbtError(_CHANGED)
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        _directory(self.root, storage_path)
        with _writer(directory):
            before = _read(self.path)
            if sha256(before).digest() != self.revision:
                raise DbtError(_CHANGED)
            default, outputs = _existing(self.path, before, self.name)
            if tuple(outputs) != self.targets:
                raise DbtError(_CHANGED)
            outputs[target] = output
            content = _render(directory, self.name, default or target, outputs)
            if len(content) > _PROFILE_LIMIT:
                raise DbtError("Adding this output would exceed the profile size limit.")
            with tempfile.NamedTemporaryFile(dir=directory, delete_on_close=False) as staged:
                staged.write(content)
                staged.flush()
                os.fsync(staged.fileno())
                staged.close()
                if (_directory(self.root, storage_path) != directory
                        or DbtFiles(self.root).config_revision != self.project_revision
                        or _read(self.path) != before):
                    raise DbtError(_CHANGED)
                if before:
                    os.replace(staged.name, self.path)
                else:
                    os.link(staged.name, self.path)
        return DbtTargetSettings(str(directory), target)
