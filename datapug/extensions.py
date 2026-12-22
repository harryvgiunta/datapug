"""Official DataPug extension discovery, lifecycle registry, and capability contracts."""
from __future__ import annotations

from dataclasses import dataclass
from importlib import metadata
import os
from pathlib import Path
from typing import Any

API_VERSION = 1
ENTRY_POINT_GROUP = "datapug.extensions"

# Pure-stdlib dbt preference schema kept in core so saved workspace.json files
# remain valid and lossless even when datapug-dbt is not installed.
POST_AI_HOOKS = ("list", "compile", "run", "build", "test")
DBT_EXECUTION_HOOKS = frozenset({"run", "build", "test"})


@dataclass(frozen=True)
class DbtPreferences:
    config_header: bool = False
    source_ctes: bool = False
    transform_ctes: bool = False
    final_cte: bool = False
    section_comments: bool = False


@dataclass(frozen=True, slots=True)
class ExtensionInfo:
    """Public metadata describing one installed DataPug extension."""

    id: str
    name: str
    version: str
    api_version: int = API_VERSION
    description: str = ""


class DataPugExtension:
    """Base interface implemented by packages exposing a `datapug.extensions` entry point."""

    info: ExtensionInfo

    def css_paths(self) -> tuple[Path, ...]:
        """Return optional Textual stylesheet files to load alongside app.tcss."""
        return ()

    def skill_packages(self) -> tuple[tuple[str, str], ...]:
        """Return ``(skill_name, resource_package)`` pairs contributed to the AI runtime."""
        return ()

    def register(self, registry: ExtensionRegistry) -> None:
        """Register hooks and capability providers onto ``registry``."""


class ExtensionRegistry:
    """Process-local registry of discovered DataPug extensions."""

    def __init__(self) -> None:
        self.extensions: dict[str, DataPugExtension] = {}
        self.load_errors: list[tuple[str, str]] = []
        self.dbt: Any | None = None
        self._css_paths: list[Path] = []
        self._skill_packages: dict[str, str] = {}
        self._loaded = False

    def register_dbt(self, provider: Any) -> None:
        self.dbt = provider

    def css_paths(self) -> tuple[Path, ...]:
        return tuple(self._css_paths)

    def skill_packages(self) -> dict[str, str]:
        return dict(self._skill_packages)

    def _activate(self, name: str, factory: Any) -> None:
        try:
            ext = factory() if callable(factory) else factory
            if not isinstance(ext, DataPugExtension):
                self.load_errors.append((name, "Extension entry point must return a DataPugExtension instance."))
                return
            info = ext.info
            if info.api_version != API_VERSION:
                self.load_errors.append(
                    (info.id or name, f"Incompatible extension API version {info.api_version} (expected {API_VERSION}).")
                )
                return
            if info.id in self.extensions:
                return
            ext.register(self)
            self.extensions[info.id] = ext
            for path in ext.css_paths():
                if path not in self._css_paths:
                    self._css_paths.append(path)
            for skill_name, package in ext.skill_packages():
                self._skill_packages[skill_name] = package
        except Exception as exc:
            self.load_errors.append((name, f"{type(exc).__name__}: {exc}"))

    def discover(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if extensions_disabled():
            return
        for ep in metadata.entry_points(group=ENTRY_POINT_GROUP):
            try:
                factory = ep.load()
            except Exception as exc:
                self.load_errors.append((ep.name, f"{type(exc).__name__}: {exc}"))
                continue
            self._activate(ep.name, factory)


_registry = ExtensionRegistry()
_disabled_override: bool | None = None


def extensions_disabled() -> bool:
    if _disabled_override is not None:
        return _disabled_override
    raw = os.environ.get("DATAPUG_DISABLE_EXTENSIONS", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def set_extensions_disabled(disabled: bool | None) -> None:
    """Test helper to force core-only mode without mutating process environment."""
    global _disabled_override
    _disabled_override = disabled
    reset_extensions()


def reset_extensions() -> None:
    """Reset the loaded extension registry (primarily for tests)."""
    global _registry
    from datapug.fs import register_project_files_opener

    register_project_files_opener(None)
    _registry = ExtensionRegistry()


def ensure_extensions_loaded() -> ExtensionRegistry:
    _registry.discover()
    return _registry


def get_registry() -> ExtensionRegistry:
    return ensure_extensions_loaded()


def get_dbt_extension() -> Any | None:
    return ensure_extensions_loaded().dbt


def dbt_extension_installed() -> bool:
    return get_dbt_extension() is not None


def require_dbt_extension(feature: str = "dbt features") -> Any:
    ext = get_dbt_extension()
    if ext is None:
        from datapug.fs import ProjectError

        raise ProjectError(
            f"{feature} require the official datapug-dbt extension. "
            "Install it with: uv tool install datapug --with datapug-dbt"
        )
    return ext
