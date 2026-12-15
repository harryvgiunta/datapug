"""Explicit local import of PGTUI configuration. Never invoked by normal startup."""
from __future__ import annotations

import os
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from datapug.credentials import CredentialError, CredentialVault, LegacyPgtuiCredentials
from datapug.source_keys import connection_template, profile_key, split_workspace_key
from datapug.storage import _empty_workspace, _JSONStore, _memory_document, _settings_document, _workspace_document, data_directory


class MigrationError(ValueError):
    """Public failure without credential values or contents of local files."""


_GROUPS = {"postgres-live": "postgres_profiles", "d1-live": "d1_profiles"}
_AI_REFS = ("api_key_ref", "headers_ref")
_DBT_FIELDS = ("dbt_enabled", "dbt_project_dir", "dbt_profiles_path", "dbt_target_override",
               "dbt_runtime_path", "dbt_sources_path", "dbt_preferences", "linked_postgres")


@dataclass(repr=False)
class _Plan:
    connections: list[tuple[str, dict]] = field(default_factory=list)
    bookmarks: dict[str, dict] = field(default_factory=dict)
    dbt_settings: dict[str, dict] = field(default_factory=dict)
    protected_dbt_outputs: dict[str, bool] = field(default_factory=dict)
    providers: list[dict] = field(default_factory=list)
    skipped: int = 0
    reenter: int = 0
    unavailable_ai: int = 0

    @property
    def changes_workspace(self) -> bool:
        return bool(self.bookmarks or self.dbt_settings or self.protected_dbt_outputs)

    def summary(self, connections_only: bool) -> str:
        counts = Counter(group for group, _ in self.connections)
        bookmarks = Counter(record["kind"] for record in self.bookmarks.values())
        summary = (f"{counts['postgres_profiles']} PostgreSQL connections, {counts['d1_profiles']} D1 connections, "
                   f"{bookmarks['parquet']} Parquet bookmarks")
        if not connections_only:
            summary += (f", {len(self.dbt_settings)} dbt workspace configurations, "
                        f"{bookmarks['disconnected']} dbt project bookmarks, {len(self.protected_dbt_outputs)} protected dbt targets, "
                        f"{len(self.providers) - self.unavailable_ai} AI providers")
        return summary


def _pgtui_settings_document(value: object) -> dict:
    """Read PGTUI v3 settings strictly for AI provider import without altering storage.py."""
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] not in (3, 4):
        raise ValueError("unsupported PGTUI settings version")
    converted = deepcopy(value)
    converted["version"] = 4
    for retired_top in (
        "ai_post_hooks",
        "ai_dbt_hooks_authorized",
        "ai_sandbox_cpus",
        "ai_sandbox_memory_mb",
        "ai_sandbox_command_timeout",
    ):
        converted.pop(retired_top, None)
    providers = converted.get("ai_providers")
    if isinstance(providers, list):
        for profile in providers:
            if isinstance(profile, dict) and isinstance(profile.get("config"), dict):
                cfg = profile["config"]
                for retired in ("max_tool_rounds", "max_tool_calls", "thinking_level", "reasoning_effort"):
                    cfg.pop(retired, None)
    return _settings_document(converted)


def _snapshot(directory: Path, name: str, *, legacy: bool = False) -> _JSONStore:
    if name == "memory":
        default, validate = {"version": 2, "functions": {}, "postgres_profiles": [], "d1_profiles": []}, _memory_document
    elif name == "settings":
        validate = _pgtui_settings_document if legacy else _settings_document
        default = _settings_document({"version": 4, "ai_providers": []})
    else:
        default, validate = _empty_workspace(), _workspace_document
    path = directory / (name + ".json")
    if path.is_symlink() or path.is_junction() or (path.exists() and not path.is_file()):
        raise MigrationError(f"Refusing a linked or non-regular {name}.json. Nothing imported.")
    # Opening a normal Session would hydrate the keyring and sweep abandoned files.
    store = _JSONStore(directory, name, default, validate, sweep=False)
    if store.error:
        raise MigrationError(f"Invalid or unreadable {name}.json. Nothing imported.")
    return store


def _check_unchanged(*stores: _JSONStore) -> None:
    for store in stores:
        if store.path.is_symlink() or store.path.is_junction() or store._read() != store._snapshot:
            raise MigrationError("Source or destination changed. Close both apps and preview the import again.")


def _check_ref(reference: str | None) -> None:
    if reference is not None and UUID(reference).hex != reference:
        raise MigrationError("Invalid PGTUI credential reference. Nothing imported.")


def _plan_dbt(plan: _Plan, old: dict, new: dict) -> None:
    for key, state in old["source_workspaces"].items():
        settings = {name: state[name] for name in _DBT_FIELDS if name in state}
        if not any(settings.values()):
            continue  # Storage fills even an untouched workspace with disabled/empty defaults.
        current = new["source_workspaces"].get(key, {})
        if any(current.get(name) for name in _DBT_FIELDS):
            plan.skipped += 1  # Never mix one project's paths, runtime or target with another's.
        else:
            plan.dbt_settings[key] = settings
    protected = old["protected_dbt_outputs"]
    plan.protected_dbt_outputs = {key: True for key in protected if key not in new["protected_dbt_outputs"]}
    plan.skipped += len(protected) - len(plan.protected_dbt_outputs)


def _plan(old: dict[str, _JSONStore], new: dict[str, _JSONStore], *, connections_only: bool) -> _Plan:
    plan = _Plan()
    existing = set(new["workspace"].document["sources"])
    existing.update(profile_key(p) for group in _GROUPS.values() for p in new["memory"].document[group])
    profiles = set()
    for group in _GROUPS.values():
        for profile in old["memory"].document[group]:
            key = profile_key(profile)
            profiles.add(key)
            if key in existing:
                plan.skipped += 1
            else:
                _check_ref(profile["credential_ref"])
                plan.connections.append((group, dict(profile)))
    for key, saved in old["workspace"].document["sources"].items():
        if key in profiles:
            continue  # A profile and its workspace bookmark are one connection.
        kind = saved["kind"]
        template = connection_template(key, kind, saved["display"], saved["path"])
        project_only = not connections_only and kind == "disconnected" and key.startswith("dbt:")
        if template is None and not project_only:
            continue
        if key in existing:
            plan.skipped += 1
        elif template is None or kind == "parquet":
            plan.bookmarks[key] = saved
        else:
            template.pop("kind")
            _, copy_id = split_workspace_key(key)
            if copy_id:
                template["workspace_id"] = copy_id
            plan.connections.append((_GROUPS[kind], {**template, "remember": False, "credential_ref": None}))
    if not connections_only:
        _plan_dbt(plan, old["workspace"].document, new["workspace"].document)
        current = new["settings"].document["ai_providers"]
        ids, names = {p["id"] for p in current}, {p["name"].casefold() for p in current}
        for profile in old["settings"].document["ai_providers"]:
            if profile["id"] in ids or profile["name"].casefold() in names:
                plan.skipped += 1
                continue
            for field_name in _AI_REFS:
                ref = profile["config"][field_name]
                _check_ref(ref)
                if ref and not profile["remember"]:
                    raise MigrationError("Session-only AI provider has a saved credential reference. Nothing imported.")
            plan.providers.append(deepcopy(profile))
    return plan


def _rekey(record: dict, fields: tuple[str, ...], reader: LegacyPgtuiCredentials,
           writer: CredentialVault, staged: list[str]) -> bool:
    # Do not write half a provider's auth if its other credential is gone.
    values: dict[str, str] = {}
    for key in fields:
        if record[key] is not None:
            value = reader.get(record[key])
            if not value:
                return False
            values[key] = value
    for key, value in values.items():
        ref = writer.put(value)  # Verified in the destination vault before publication.
        staged.append(ref)
        record[key] = ref
    return True


def _apply(plan: _Plan, old: dict[str, _JSONStore], new: dict[str, _JSONStore]) -> None:
    reader = LegacyPgtuiCredentials(old["memory"].path.parent)
    writer = CredentialVault(new["memory"].path.parent)
    staged: dict[str, list[str]] = {name: [] for name in new}
    changed: list[str] = []
    published: list[str] = []
    try:
        with ExitStack() as locks:
            for store in new.values():
                lockfile = store.path.with_suffix(".lock")
                if lockfile.is_symlink() or lockfile.is_junction():
                    raise MigrationError("Cannot lock a linked DataPug destination.")
                locks.enter_context(store._writer_lock())
            _check_unchanged(*old.values(), *new.values())
            for group, record in plan.connections:
                found = _rekey(record, ("credential_ref",), reader, writer, staged["memory"])
                if not found or record.get("remember") is False or (group == "d1_profiles" and record["credential_ref"] is None):
                    # An unavailable password is not permission to attempt passwordless login.
                    record.update(remember=False, credential_ref=None)
                    plan.reenter += 1
                new["memory"].document[group].append(record)
            if plan.connections:
                changed.append("memory")
            if plan.changes_workspace:
                workspace = new["workspace"].document
                workspace["sources"].update(plan.bookmarks)
                for key, settings in plan.dbt_settings.items():
                    state = workspace["source_workspaces"].setdefault(key, {
                        "document_id": "", "function_draft": None, "active_view": "workspace",
                    })
                    state.update(settings)
                workspace["protected_dbt_outputs"].update(plan.protected_dbt_outputs)
                changed.append("workspace")
            if plan.providers:
                settings = new["settings"].document
                imported_ids = []
                for provider in plan.providers:
                    if not _rekey(provider["config"], _AI_REFS, reader, writer, staged["settings"]):
                        plan.unavailable_ai += 1
                        continue
                    settings["ai_providers"].append(provider)
                    imported_ids.append(provider["id"])
                if imported_ids:
                    if not settings["ai_active_provider"]:
                        active = old["settings"].document["ai_active_provider"]
                        settings["ai_active_provider"] = active if active in imported_ids else imported_ids[0]
                    changed.append("settings")
            for name in changed:
                new[name]._validate(new[name].document)
            _check_unchanged(*old.values(), *new.values())
            for name in changed:
                new[name]._save(new[name].document)
                staged[name].clear()  # These credentials now belong to a durable document.
                published.append(name)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        cleanup_failed = False
        for refs in staged.values():
            for ref in refs:
                try:
                    writer.delete(ref)
                except CredentialError:
                    cleanup_failed = True
        if isinstance(exc, CredentialError):
            reason = "Cannot read or verify credentials. Unlock the OS keyring under the original user account, then retry."
        elif isinstance(exc, MigrationError):
            reason = str(exc)
        else:
            reason = "Cannot publish the import. Check directory permissions and close both apps before retrying."
        progress = (" Already imported: " + ", ".join(published) + ". Rerunning skips existing records."
                    if published else " No records were imported.")
        raise MigrationError(reason + progress + (" Some unused new keyring entries could not be removed." if cleanup_failed else "")) from None


def migrate_from_pgtui(directory: str = "", *, apply: bool = False, connections_only: bool = False) -> str:
    """Import missing configuration without changing drafts, active workspace or AI permissions."""
    try:
        source = Path(directory or os.environ.get("PGTUI_DATA_DIR") or Path.home() / ".pgtui").expanduser().resolve()
        dest = data_directory().expanduser().resolve()
        if source == dest or source in dest.parents or dest in source.parents:
            raise MigrationError("Use separate, non-overlapping directories for PGTUI and DataPug.")
        if source.name.casefold() in {".anyql", ".d8r"} or not source.is_dir():
            raise MigrationError("No PGTUI data directory found. Supply the original data directory after --migrate-from-pgtui.")
        names = ("memory", "workspace") if connections_only else ("memory", "workspace", "settings")
        old = {name: _snapshot(source, name, legacy=True) for name in names}
        if all(s._snapshot is None for s in old.values()):
            raise MigrationError("No saved PGTUI data found for this import. Use the original data directory, not the Git checkout.")
        new = {name: _snapshot(dest, name) for name in names}
        plan = _plan(old, new, connections_only=connections_only)
        if not apply:
            return (f"Preview: {plan.summary(connections_only)}. Existing records skipped: {plan.skipped}.\n"
                    "No changes or keyring access. To import, repeat this command with --apply.")
        if not (plan.connections or plan.changes_workspace or plan.providers):
            return f"Nothing to import. Existing records skipped: {plan.skipped}."
        _apply(plan, old, new)
        return (f"Imported: {plan.summary(connections_only)}. Existing records skipped: {plan.skipped}.\n"
                f"Connections needing credential re-entry: {plan.reenter}."
                + ("" if connections_only else f" AI providers skipped for missing credentials: {plan.unavailable_ai}.")
                + " Original PGTUI data is unchanged.")
    except MigrationError:
        raise
    except (OSError, ValueError, TypeError, RecursionError, RuntimeError):
        raise MigrationError("Cannot read valid local PGTUI/DataPug metadata. Check the original directory and file formats.") from None
