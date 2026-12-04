"""Discover dbt target names without rendering profiles or retaining credentials."""
from __future__ import annotations

import ntpath
import os
import re
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Mapping

from pugtui.dbt import DbtError, _literal, _yaml

_PROFILE_LIMIT = 1024 * 1024
_TARGET_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")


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
