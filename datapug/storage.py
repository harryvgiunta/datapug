"""Atomic metadata/settings storage; credentials live only in the OS vault.

New directories and files are owner-only on POSIX; Windows uses filesystem ACLs.
DataPug uses its own data directory and never migrates another application's files.
"""

from __future__ import annotations

import errno
import json
import os
import re
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, fields
from pathlib import Path
import tempfile
from threading import local
import time
from uuid import UUID, uuid4

from datapug.ai.client import AIConfig, EFFORT_LEVELS
from datapug.credentials import CredentialError, CredentialVault
from datapug.dbt_preferences import DbtPreferences, POST_AI_HOOKS
from datapug.formatting import normalize_formatting_profiles
from datapug.keybindings import completion_keymap, normalize_keybindings
from datapug.repo_formatting import REPO_FORMATTER_MODE_KEYS
from datapug.source_keys import connection_template, is_d1_key, profile_key, split_workspace_key
from datapug.themes import DEFAULT_THEME, THEMES

# Orphaned staging files, unlike OS locks, can survive a crashed process.
_STALE_SECONDS = 60.0
_WINDOWS_REPLACE_RETRY = os.name == "nt"

_DBT_PREFERENCE_FIELDS = {field.name for field in fields(DbtPreferences)}

DEFAULT_QUERY_TIMEOUT = 30
MAX_QUERY_TIMEOUT = 3600
AI_EXECUTION_MODES = ("overlay", "sandbox", "trusted_host")
DEFAULT_AI_EXECUTION_MODE = "trusted_host"


def validate_query_timeout(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_QUERY_TIMEOUT:
        raise ValueError(f"Enter a whole number from 1 to {MAX_QUERY_TIMEOUT:,} seconds.")
    return value


def data_directory() -> Path:
    """Resolve the user data directory without creating it."""
    override = os.environ.get("DATAPUG_DATA_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".datapug"


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise ValueError("invalid JSON constant")


def _record(value: object, keys: set[str], label: str) -> dict:
    if not isinstance(value, dict) or value.keys() != keys:
        raise ValueError(f"{label} must contain exactly {', '.join(sorted(keys))}")
    return value


def _text(value: object, label: str, *, nonempty: bool = False) -> None:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        raise ValueError(f"{label} must be {'a nonempty string' if nonempty else 'a string'}")


def _profile_record(profile: object, fields: set[str], label: str) -> None:
    if isinstance(profile, dict) and "workspace_id" in profile:
        workspace_id = profile["workspace_id"]
        if not isinstance(workspace_id, str) or not re.fullmatch(r"[0-9a-f]{32}", workspace_id):
            raise ValueError("invalid connection workspace ID")
        fields.add("workspace_id")
    if isinstance(profile, dict) and "workspace_key" in profile:
        key = profile["workspace_key"]
        kind = "d1-live" if "account_id" in fields else "postgres-live"
        if (not isinstance(key, str) or connection_template(key, kind, "") is None
                or split_workspace_key(key)[1] != profile.get("workspace_id", "")):
            raise ValueError("invalid edited connection workspace")
        fields.add("workspace_key")
    if isinstance(profile, dict) and "remember" in profile:
        if profile["remember"] is not False:
            raise ValueError("invalid connection credential preference")
        fields.add("remember")
    _record(profile, fields, label)


def _validate(value: object) -> dict:
    """Validate structure, never parse/execute bodies against the active schema."""
    if isinstance(value, dict):
        value = {"d1_profiles": [], **value}
    document = _record(value, {"version", "functions", "postgres_profiles", "d1_profiles"}, "memory")
    if type(document["version"]) is not int or document["version"] != 1:
        raise ValueError("unsupported memory version (expected 1)")
    functions = document["functions"]
    if not isinstance(functions, dict):
        raise ValueError("functions must map source keys to definition lists")
    for key in functions:
        _text(key, "function source key", nonempty=True)
    groups = functions.values()
    for group in groups:
        if not isinstance(group, list):
            raise ValueError("source functions must be a list")
        names = set()
        for function in group:
            keys = {"name", "params", "body", "description"}
            if isinstance(function, dict) and "param_types" in function:
                keys.add("param_types")
            fn = _record(function, keys, "function")
            _text(fn["name"], "function name", nonempty=True)
            _text(fn["body"], "function body")
            _text(fn["description"], "function description")
            if fn["name"] in names:
                raise ValueError("duplicate function name")
            names.add(fn["name"])
            if not isinstance(fn["params"], list):
                raise ValueError("function params must be an ordered list")
            for param in fn["params"]:
                _text(param, "function parameter", nonempty=True)
            if len(set(fn["params"])) != len(fn["params"]):
                raise ValueError("duplicate function parameter")
            types = fn.get("param_types", [])
            if (not isinstance(types, list) or (types and len(types) != len(fn["params"]))
                    or any(kind not in ("expression", "identifier", "relation") for kind in types)):
                raise ValueError("invalid function parameter types")
    postgres_profiles = document["postgres_profiles"]
    if not isinstance(postgres_profiles, list):
        raise ValueError("postgres_profiles must be a list")
    identities = set()
    for profile in postgres_profiles:
        _profile_record(profile, {"host", "port", "database", "user", "password", "schema", "sslmode", "display"}, "PostgreSQL profile")
        for key, text in profile.items():
            if key != "remember":
                _text(text, f"PostgreSQL profile {key}", nonempty=key != "password")
        if not profile["port"].isascii() or not profile["port"].isdigit() or not 1 <= int(profile["port"]) <= 65535:
            raise ValueError("PostgreSQL port must be between 1 and 65535")
        if profile["sslmode"] not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}:
            raise ValueError("invalid PostgreSQL SSL mode")
        identity = profile_key(profile)
        if identity in identities:
            raise ValueError("duplicate PostgreSQL profile")
        identities.add(identity)
    if not isinstance(document["d1_profiles"], list):
        raise ValueError("d1_profiles must be a list")
    identities = set()
    for profile in document["d1_profiles"]:
        _profile_record(profile, {"account_id", "database", "api_token", "display"}, "D1 profile")
        for key, text in profile.items():
            if key != "remember":
                _text(text, f"D1 profile {key}", nonempty=key != "api_token")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", profile["account_id"]):
            raise ValueError("D1 account ID must contain 32 hexadecimal characters")
        try:
            database = str(UUID(profile["database"]))
        except ValueError:
            raise ValueError("D1 saved database must be a resolved UUID") from None
        identity = profile_key(dict(profile, database=database))
        if identity in identities:
            raise ValueError("duplicate D1 profile")
        identities.add(identity)
    document = deepcopy(document)
    for profile in document["postgres_profiles"]:
        if profile["password"]:
            profile["display"] = profile["display"].replace(profile["password"], "[redacted]")
    for profile in document["d1_profiles"]:
        profile["account_id"] = profile["account_id"].lower()
        profile["database"] = str(UUID(profile["database"]))
        if profile["api_token"]:
            profile["display"] = profile["display"].replace(profile["api_token"], "[redacted]")
    return deepcopy(document)


def _settings(value: object) -> dict:
    """Validate editable settings and fill omitted keys without retaining aliases."""
    defaults = {
        "version": 4, "intellisense": True,
        "completion_keys": {},
        "keybindings": {},
        "completion_auto_from": True,
        "completion_auto_cte_from": True,
        "completion_qualify_columns": True,
        "entry_screen": True,
        "setup_guide": "",
        "update_mode": "notify",
        "theme": DEFAULT_THEME,
        "panes": {"results": True, "sql": True, "history": True, "schema": True, "ai": False},
        "pane_sizes": {"explorer": 36, "ai": 44, "editor": 22},
        "source": "postgres",
        "default_rows": 50,
        "value_cache_enabled": True,
        "value_cache_limit": 1000,
        "formatting": {},
        "ai_auto_accept": False,
        "ai_allow_sample_data": False,
        "ai_allow_schema_refreshes": True,
        "ai_test_queries": True,
        "ai_allow_query_execution": False,
        "ai_dbt_hooks_authorized": False,
        "ai_post_hooks": [],
        "ai_completion": False,
        "ai_auto_document_pages": False,
        "ai_providers": [],
        "ai_active_provider": "",
        "omp_bin": "",
        "ai_task_elapsed_seconds": 14_400,
        "ai_sandbox_cpus": 4,
        "ai_sandbox_memory_mb": 4096,
        "ai_sandbox_command_timeout": 600,
    }
    if not isinstance(value, dict) or not value.keys() <= defaults.keys():
        raise ValueError("invalid settings fields")
    document = defaults | value
    if type(document["version"]) is not int or document["version"] != 4:
        raise ValueError("unsupported settings version (expected 4)")
    for key in ("intellisense", "completion_auto_from", "completion_auto_cte_from", "completion_qualify_columns"):
        if type(document[key]) is not bool:
            raise ValueError(f"{key} must be a boolean")
    document["completion_keys"] = completion_keymap(document["completion_keys"])
    document["keybindings"] = normalize_keybindings(document["keybindings"])
    document["formatting"] = normalize_formatting_profiles(document["formatting"])
    if type(document["entry_screen"]) is not bool:
        raise ValueError("entry_screen must be a boolean")
    if document["setup_guide"] not in ("", "skipped", "completed"):
        raise ValueError("setup_guide must be empty, skipped or completed")
    if document["update_mode"] not in ("off", "notify", "auto"):
        raise ValueError("update_mode must be off, notify or auto")
    if not isinstance(document["theme"], str) or document["theme"] not in THEMES:
        raise ValueError("Choose a supported theme from Settings → Theme.")
    if type(document["ai_auto_accept"]) is not bool:
        raise ValueError("ai_auto_accept must be a boolean")
    for field in ("ai_allow_sample_data", "ai_allow_schema_refreshes", "ai_test_queries",
                  "ai_allow_query_execution", "ai_dbt_hooks_authorized", "ai_completion",
                  "ai_auto_document_pages"):
        if type(document[field]) is not bool:
            raise ValueError(f"{field} must be a boolean")
    _text(document["omp_bin"], "omp_bin")
    if len(document["omp_bin"]) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in document["omp_bin"]):
        raise ValueError("OMP binary path must be at most 4096 printable characters.")
    task_elapsed = document["ai_task_elapsed_seconds"]
    if type(task_elapsed) is not int or (task_elapsed != 0 and not 60 <= task_elapsed <= 86400):
        raise ValueError("AI task elapsed ceiling (seconds) must be 0 (unlimited) or an integer between 60 and 86400.")
    for field, minimum, maximum, label in (
        ("ai_sandbox_cpus", 1, 64, "AI sandbox CPUs"),
        ("ai_sandbox_memory_mb", 256, 65536, "AI sandbox memory (MiB)"),
        ("ai_sandbox_command_timeout", 5, 3600, "AI sandbox command timeout (seconds)"),
    ):
        val = document[field]
        if type(val) is not int or not minimum <= val <= maximum:
            raise ValueError(f"{label} must be an integer between {minimum} and {maximum}.")
    hooks = document["ai_post_hooks"]
    if (type(hooks) not in (list, tuple) or len(hooks) > len(POST_AI_HOOKS)
            or any(type(hook) is not str or hook not in POST_AI_HOOKS for hook in hooks)
            or len(set(hooks)) != len(hooks)):
        raise ValueError(f"ai_post_hooks must be an ordered list of distinct commands from: {', '.join(POST_AI_HOOKS)}.")
    document["ai_post_hooks"] = list(hooks)
    if type(document["value_cache_enabled"]) is not bool:
        raise ValueError("Cache column values must be a boolean.")
    if type(document["value_cache_limit"]) is not int or not 1 <= document["value_cache_limit"] <= 10_000:
        raise ValueError("Values per column must be an integer between 1 and 10000.")
    for field in ("panes", "pane_sizes"):
        provided = document[field]
        if not isinstance(provided, dict) or not provided.keys() <= defaults[field].keys():
            raise ValueError(f"invalid {field} settings fields")
        document[field] = defaults[field] | provided
    if any(type(visible) is not bool for visible in document["panes"].values()):
        raise ValueError("pane visibility must be a boolean")
    if any(type(size) is not int or not 1 <= size <= 1000 for size in document["pane_sizes"].values()):
        raise ValueError("Pane sizes must be integers between 1 and 1000 terminal cells.")
    _text(document["source"], "source", nonempty=True)
    if type(document["default_rows"]) is not int or not 0 <= document["default_rows"] <= 1_000_000:
        raise ValueError("Default rows returned must be an integer between 0 and 1000000 (0 uses the preview cap).")
    if not isinstance(document["ai_providers"], list):
        raise ValueError("invalid AI provider profiles")
    ids, names = set(), set()
    profiles = []
    config_defaults = asdict(AIConfig())
    for value in document["ai_providers"]:
        profile = deepcopy(_record(value, {"id", "name", "config", "remember"}, "AI provider"))
        _text(profile["id"], "AI provider id", nonempty=True)
        if str(UUID(profile["id"])) != profile["id"] or profile["id"] in ids:
            raise ValueError("invalid or duplicate AI provider id")
        _text(profile["name"], "AI provider name", nonempty=True)
        profile["name"] = profile["name"].strip()
        if len(profile["name"]) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in profile["name"]):
            raise ValueError("AI provider name must be at most 80 characters without control characters.")
        if profile["name"].casefold() in names:
            raise ValueError("AI provider names must be unique.")
        if type(profile["remember"]) is not bool:
            raise ValueError("AI provider remember must be a boolean")
        ai = profile["config"]
        if not isinstance(ai, dict) or not ai.keys() <= config_defaults.keys():
            raise ValueError("invalid AI config fields")
        ai = config_defaults | ai
        for field in ("base_url", "model", "api_key", "headers"):
            _text(ai[field], f"AI {field}")
        config = AIConfig(**ai)
        if any(ai[field] for field in ("base_url", "model", "api_key", "headers")):
            config.validate()
        else:
            config.validate_limits()
        profile["config"] = ai
        profiles.append(profile)
        ids.add(profile["id"])
        names.add(profile["name"].casefold())
    _text(document["ai_active_provider"], "active AI provider")
    if document["ai_active_provider"] not in ids and (ids or document["ai_active_provider"]):
        raise ValueError("active AI provider is not registered")
    document["ai_providers"] = profiles
    return document


def _reference(value: object) -> None:
    if value is not None:
        _text(value, "credential reference", nonempty=True)


def _memory_document(value: object) -> dict:
    if isinstance(value, dict):
        value = {"d1_profiles": [], **value}
    document = _record(value, {"version", "functions", "postgres_profiles", "d1_profiles"}, "memory")
    if type(document["version"]) is not int or document["version"] != 2:
        raise ValueError("unsupported saved memory version (expected 2)")
    runtime = {"version": 1, "functions": document["functions"]}
    for group, secret in (("postgres_profiles", "password"), ("d1_profiles", "api_token")):
        if not isinstance(document[group], list):
            raise ValueError("invalid saved connection profiles")
        profiles = []
        for profile in document[group]:
            if not isinstance(profile, dict) or "credential_ref" not in profile or secret in profile:
                raise ValueError("invalid credential metadata")
            _reference(profile["credential_ref"])
            if profile.get("remember") is False and profile["credential_ref"] is not None:
                raise ValueError("session-only connection cannot reference saved credentials")
            profiles.append({**{key: item for key, item in profile.items() if key != "credential_ref"}, secret: ""})
        runtime[group] = profiles
    normalized = _validate(runtime)
    document = deepcopy(document)
    for stored, profile in zip(document["d1_profiles"], normalized["d1_profiles"]):
        stored["account_id"], stored["database"] = profile["account_id"], profile["database"]
    return deepcopy(document)


def _settings_document(value: object) -> dict:
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 4:
        raise ValueError("unsupported saved settings version (expected 4)")
    profiles = value.get("ai_providers")
    if not isinstance(profiles, list):
        raise ValueError("invalid saved AI provider profiles")
    runtime = deepcopy(value)
    for profile in runtime["ai_providers"]:
        if not isinstance(profile, dict) or not isinstance(profile.get("config"), dict):
            raise ValueError("invalid AI provider metadata")
        ai = profile["config"]
        for secret in ("api_key", "headers"):
            reference = f"{secret}_ref"
            if secret in ai or reference not in ai:
                raise ValueError("invalid AI credential metadata")
            _reference(ai.pop(reference))
            ai[secret] = ""
    document = _settings(runtime)
    for profile, stored in zip(document["ai_providers"], profiles):
        for secret in ("api_key", "headers"):
            profile["config"].pop(secret)
            profile["config"][f"{secret}_ref"] = stored["config"][f"{secret}_ref"]
    return document


class _JSONStore:
    """One loaded snapshot; errors preserve the file and block unsafe writes."""

    _lock_timeout = 0.0

    def __init__(self, data_dir: Path | None, name: str, default: dict, validate, *, sweep: bool = True) -> None:
        self.path = (data_directory() if data_dir is None else Path(data_dir)) / f"{name}.json"
        self._name = name
        self._validate = validate
        self._lock_state = local()
        self.error = ""
        self.document = default
        self._snapshot: bytes | None = None
        try:
            self._snapshot = self._read()
            if self._snapshot is not None:
                self.document = self._decode(self._snapshot)
        except (OSError, ValueError, RecursionError):
            self.error = (
                f"Cannot load local {self._name} at {self.path}: invalid or unreadable file. "
                "The original file is unchanged; repair it or move it aside, then restart DataPug. "
                "Local saves are disabled until restart."
            )
        if sweep:
            self._sweep()

    def _decode(self, data: bytes) -> dict:
        return self._validate(json.loads(data.decode("utf-8"), object_pairs_hook=_object,
                                         parse_constant=_constant))

    def _read(self) -> bytes | None:
        if self.path.is_symlink() or self.path.is_junction():
            raise ValueError(f"Refusing linked local {self._name} file at {self.path}.")
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def _sweep(self) -> None:
        """Remove abandoned staging files, never one owned by a slow writer."""
        deadline = time.time() - _STALE_SECONDS
        try:
            artifacts = [p for p in self.path.parent.glob(f".{self._name}-*.tmp")
                         if p.stat().st_mtime < deadline]
            if artifacts:
                with self._writer_lock():
                    for artifact in artifacts:
                        artifact.unlink(missing_ok=True)
        except (OSError, ValueError):
            return

    @contextmanager
    def _writer_lock(self):
        # Independent opens must lock the same inode for its entire lifetime.
        # Closing the descriptor (including on process exit) releases ownership.
        if getattr(self._lock_state, "owner", None) == os.getpid():
            yield
            return
        fd = None
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock_path = self.path.with_suffix(".lock")
            if lock_path.is_symlink() or (hasattr(lock_path, "is_junction") and lock_path.is_junction()):
                raise ValueError(f"Refusing linked lock file at {lock_path}.")
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o600)
            deadline = time.monotonic() + self._lock_timeout
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK, errno.EWOULDBLOCK):
                        raise
                    if time.monotonic() >= deadline:
                        raise ValueError(f"Local {self._name} is busy at {self.path}. "
                                         "Retry after the other writer finishes.") from None
                    time.sleep(0.01)
            self._lock_state.owner = os.getpid()
            try:
                yield
            finally:
                del self._lock_state.owner
        finally:
            if fd is not None:
                os.close(fd)

    def _for_disk(self, document: dict, current: bytes | None) -> dict:
        if current != self._snapshot:
            raise ValueError(
                f"Local {self._name} changed outside this session at {self.path}; nothing was saved. "
                f"Copy your unsaved draft and restart DataPug to load the latest {self._name}."
            )
        return document

    def _save(self, value: dict) -> bool:
        """Commit under the lock; report whether the disk document differs from the local one."""
        if self.error:
            raise ValueError(self.error)
        document = self._validate(value)
        try:
            with self._writer_lock():
                return self._write_locked(document)
        except OSError:
            raise ValueError(
                f"Cannot save local {self._name} at {self.path}. "
                "Nothing was changed; check directory permissions and free disk space, then retry."
            ) from None

    def _write_locked(self, document: dict) -> bool:
        temporary: str | None = None
        try:
            current = self._read()
            published = self._for_disk(document, current)
            try:
                data = (json.dumps(published, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            except (ValueError, UnicodeError, RecursionError):
                raise ValueError(f"Invalid local {self._name}; nothing was saved.") from None
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix=f".{self._name}-", suffix=".tmp", dir=self.path.parent, delete=False,
            ) as stream:
                temporary = stream.name
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            # Detect external edits made while the temporary file was being written
            # and before each Windows replacement retry.
            if _WINDOWS_REPLACE_RETRY:
                for attempt in range(5):
                    try:
                        if self._read() != current:
                            raise ValueError(
                                f"Local {self._name} changed outside this session at {self.path}; nothing was saved. "
                                "Retry after the other writer finishes."
                            )
                        os.replace(temporary, self.path)
                        break
                    except PermissionError:
                        if attempt == 4:
                            raise
                        time.sleep(0.01 * (attempt + 1))
            else:
                if self._read() != current:
                    raise ValueError(
                        f"Local {self._name} changed outside this session at {self.path}; nothing was saved. "
                        "Retry after the other writer finishes."
                    )
                os.replace(temporary, self.path)
            temporary = None
        finally:
            # Cleanup must not turn a successful replace into a reported failed save.
            if temporary is not None:
                try:
                    Path(temporary).unlink(missing_ok=True)
                except OSError:
                    pass
        self._snapshot = data
        self.document = document
        return published is not document and published != document


def no_saved_state(*stores: _JSONStore) -> bool:
    """Only offer first-run setup when the session's own stores are unambiguously new."""
    if any(store.error or store._snapshot is not None for store in stores):
        return False
    # A recovery directory can outlive workspace.json. Check names only, without
    # following links or opening drafts. This also catches dangling store links.
    filenames = {store.path.name for store in stores}
    try:
        with os.scandir(stores[0].path.parent) as entries:
            return not any(entry.name in filenames or entry.name.startswith("workspace-recovery-")
                           for entry in entries)
    except FileNotFoundError:
        return True
    except OSError:
        return False


class _CredentialStore(_JSONStore):
    """Keep the validated disk snapshot separate from hydrated runtime values."""

    _missing_warning = "Saved credentials are unavailable in the OS credential vault. Unlock the vault or re-enter credentials; affected connections are blocked. Metadata and references are preserved."

    def _credential_state(self) -> None:
        self._vault = CredentialVault(self.path.parent)
        self._disk = deepcopy(self.document)
        self._secret_values: dict[str, str] = {}
        self.credential_warning = ""

    def _warn(self, message: str) -> None:
        if message not in self.credential_warning:
            self.credential_warning = "\n".join(filter(None, (self.credential_warning, message)))

    def _missing(self) -> None:
        self._warn(self._missing_warning)

    def _clear_missing(self) -> None:
        self.credential_warning = "\n".join(
            line for line in self.credential_warning.splitlines() if line != self._missing_warning
        )

    def _get(self, reference: str | None) -> str | None:
        if reference is None:
            return None
        try:
            value = self._vault.get(reference)
        except CredentialError:
            value = None
        if value is None:
            self._missing()
        else:
            self._secret_values[reference] = value
        return value

    def _discard(self, references: set[str]) -> None:
        for reference in references:
            try:
                self._vault.delete(reference)
            except CredentialError:
                self._warn("An unused credential could not be removed from the OS vault. The committed file and its credentials remain valid.")
            self._secret_values.pop(reference, None)

    def _reference_for(self, payload: str | None, previous: str | None, created: set[str]) -> str | None:
        # An explicit empty secret is keyless authentication, not a lost entry.
        # Persist null so local/passwordless targets need no credential service.
        if payload is None or payload == "":
            return None
        if previous is not None and previous in self._secret_values and self._secret_values[previous] == payload:
            return previous
        reference = self._vault.put(payload)
        created.add(reference)
        self._secret_values[reference] = payload
        return reference

    @staticmethod
    def _references(document: dict) -> set[str]:
        if "ai_providers" in document:
            return {profile["config"][field] for profile in document["ai_providers"]
                    for field in ("api_key_ref", "headers_ref") if profile["config"][field] is not None}
        return {profile["credential_ref"]
                for group in ("postgres_profiles", "d1_profiles") for profile in document[group]
                if profile["credential_ref"] is not None}

    def _commit(self, disk: dict, runtime: dict, pending: list[tuple[dict, str, str, str | None]]) -> None:
        self._validate(disk)  # Validate every profile before writing the first vault entry.
        created: set[str] = set()
        try:
            for metadata, field, payload, previous_ref in pending:
                metadata[field] = self._reference_for(payload, previous_ref, created)
            self._save(disk)
        except Exception:
            self._discard(created)
            raise
        previous = self._references(self._disk)
        self._disk = self.document
        self.document = deepcopy(runtime)
        self._discard(previous - self._references(self._disk))


class MemoryStore(_CredentialStore):
    """Source-scoped SQL functions and native connection metadata with vault references."""

    def __init__(self, data_dir: Path | None = None) -> None:
        super().__init__(data_dir, "memory", {
            "version": 2, "functions": {}, "postgres_profiles": [], "d1_profiles": [],
        }, _memory_document)
        self._credential_state()
        runtime = {**deepcopy(self.document), "version": 1, "postgres_profiles": [], "d1_profiles": []}
        if not self.error:
            for group, secret in (("postgres_profiles", "password"), ("d1_profiles", "api_token")):
                for stored in self._disk[group]:
                    reference = stored["credential_ref"]
                    value = self._get(reference)
                    profile = {key: item for key, item in stored.items() if key != "credential_ref"}
                    profile[secret] = value if value is not None else ""
                    if stored.get("remember") is False:
                        profile["credentials_missing"] = True
                    elif value is None and (reference is not None or group == "d1_profiles"):
                        profile["credentials_missing"] = True
                        self._missing()
                    runtime[group].append(profile)
        self.document = runtime

    @staticmethod
    def validate_profile(profile: dict) -> dict:
        return _validate({"version": 1, "functions": {}, "postgres_profiles": [profile]})["postgres_profiles"][0]

    @staticmethod
    def validate_d1_profile(profile: dict) -> dict:
        validated = _validate({"version": 1, "functions": {}, "postgres_profiles": [],
                               "d1_profiles": [profile]})["d1_profiles"][0]
        _text(validated["api_token"], "D1 API token", nonempty=True)
        return validated

    def save(self, functions: dict[str, list[dict]],
             postgres_profiles: list[dict[str, str]] | None = None,
             d1_profiles: list[dict[str, str]] | None = None) -> None:
        if self.error:
            raise ValueError(self.error)
        supplied = {"postgres_profiles": self.document["postgres_profiles"] if postgres_profiles is None else postgres_profiles,
                    "d1_profiles": self.document["d1_profiles"] if d1_profiles is None else d1_profiles}
        complete = {"version": 1, "functions": functions}
        # Validate both groups before creating any vault entries.
        for group, profiles in supplied.items():
            if not isinstance(profiles, list):
                raise ValueError("invalid saved connection profiles")
            complete[group] = []
            for profile in profiles:
                if isinstance(profile, dict) and profile.get("credentials_missing"):
                    if profile not in self.document[group]:
                        raise CredentialError("Re-enter missing credentials before changing this connection.")
                    complete[group].append({key: value for key, value in profile.items() if key != "credentials_missing"})
                else:
                    complete[group].append(profile)
        normalized = _validate(complete)
        runtime = {"version": 1, "functions": normalized["functions"], "postgres_profiles": [], "d1_profiles": []}
        disk = {**runtime, "version": 2, "postgres_profiles": [], "d1_profiles": []}
        pending = []
        for group, secret in (("postgres_profiles", "password"), ("d1_profiles", "api_token")):
            old = {profile_key(profile): profile for profile in self._disk[group]}
            for original, profile in zip(supplied[group], normalized[group]):
                previous = old.get(profile_key(profile), {})
                if profile.get("remember") is False:
                    metadata = {key: value for key, value in profile.items() if key != secret}
                    metadata["credential_ref"] = None
                    profile.update({secret: "", "credentials_missing": True})
                elif original.get("credentials_missing"):
                    metadata = deepcopy(previous)
                    profile["credentials_missing"] = True
                else:
                    if group == "d1_profiles":
                        _text(profile[secret], "D1 API token", nonempty=True)
                    metadata = {key: value for key, value in profile.items() if key != secret}
                    metadata["credential_ref"] = None
                    pending.append((metadata, "credential_ref", profile[secret], previous.get("credential_ref")))
                disk[group].append(metadata)
                runtime[group].append(profile)
        self._commit(disk, runtime, pending)
        if not any(profile.get("credentials_missing") and profile.get("remember") is not False
                   for group in ("postgres_profiles", "d1_profiles") for profile in runtime[group]):
            self._clear_missing()


class SettingsStore(_CredentialStore):
    """Provider metadata is durable; keys and header values live only in the vault."""

    def __init__(self, data_dir: Path | None = None) -> None:
        super().__init__(data_dir, "settings", _settings({}), _settings_document)
        self._credential_state()
        self.missing_ai_credentials: dict[str, set[str]] = {}
        if self.error:
            self.document = _settings({})
            return
        runtime = deepcopy(self.document)
        for profile in runtime["ai_providers"]:
            for secret in ("api_key", "headers"):
                reference = profile["config"].pop(f"{secret}_ref")
                value = self._get(reference)
                profile["config"][secret] = value if value is not None else ""
                if reference is not None and value is None:
                    self.missing_ai_credentials.setdefault(profile["id"], set()).add(secret)
        self.document = runtime

    def matches_saved_snapshot(self) -> bool:
        """Compare the saved settings bytes without loading provider credentials."""
        try:
            return self._snapshot is not None and self._read() == self._snapshot
        except (OSError, ValueError):
            return False

    @property
    def ai_credentials_missing(self) -> bool:
        return bool(self.missing_ai_credentials.get(self.document["ai_active_provider"]))

    def save(self, document: dict) -> None:
        if self.error:
            raise ValueError(self.error)
        runtime = _settings(document)
        disk = deepcopy(runtime)
        old = {profile["id"]: profile for profile in self._disk["ai_providers"]}
        missing: dict[str, set[str]] = {}
        pending = []
        for profile in disk["ai_providers"]:
            previous = old.get(profile["id"])
            same_origin = previous is not None and previous["config"]["base_url"] == profile["config"]["base_url"]
            for secret in ("api_key", "headers"):
                payload = profile["config"].pop(secret)
                field = f"{secret}_ref"
                reference = previous["config"][field] if previous is not None and same_origin else None
                unresolved = secret in self.missing_ai_credentials.get(profile["id"], ()) and not payload
                if unresolved and not same_origin:
                    raise CredentialError("Re-enter missing AI credentials before changing the provider URL.")
                if unresolved:
                    missing.setdefault(profile["id"], set()).add(secret)
                if profile["remember"] and unresolved:
                    profile["config"][field] = reference
                else:
                    profile["config"][field] = None
                    if profile["remember"]:
                        pending.append((profile["config"], field, payload, reference))
        self._commit(disk, runtime, pending)
        self.missing_ai_credentials = missing
        if not missing:
            self._clear_missing()


def _cursor(value: object) -> None:
    if not isinstance(value, list) or len(value) != 2 or any(type(item) is not int or item < 0 for item in value):
        raise ValueError("invalid workspace cursor")


def _chat_messages(messages: object) -> None:
    """Only complete exchanges may be replayed; loading never executes tools."""
    if not isinstance(messages, list):
        raise ValueError("chat messages must be a list")
    next_role = "user"
    pending: set[str] = set()
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("invalid chat message")
        role = message.get("role")
        if role != next_role:
            raise ValueError("incomplete chat exchange")
        if role == "user":
            _record(message, {"role", "content"}, "user message")
            _text(message["content"], "user message")
            next_role = "assistant"
        elif role == "assistant":
            calls = message.get("tool_calls")
            if calls is None:
                _record(message, {"role", "content"}, "assistant message")
                _text(message["content"], "assistant message", nonempty=True)
                next_role = "user"
            else:
                _record(message, {"role", "content", "tool_calls"}, "assistant tool message")
                if message["content"] is not None:
                    _text(message["content"], "assistant message")
                if not isinstance(calls, list) or not calls:
                    raise ValueError("invalid saved tool calls")
                for call in calls:
                    _record(call, {"id", "type", "function"}, "tool call")
                    _text(call["id"], "tool call id", nonempty=True)
                    if call["type"] != "function" or call["id"] in pending:
                        raise ValueError("invalid saved tool call")
                    function = _record(call["function"], {"name", "arguments"}, "tool function")
                    _text(function["name"], "tool function name", nonempty=True)
                    _text(function["arguments"], "tool arguments")
                    pending.add(call["id"])
                next_role = "tool"
        else:
            _record(message, {"role", "tool_call_id", "content"}, "tool result")
            _text(message["tool_call_id"], "tool result id", nonempty=True)
            _text(message["content"], "tool result")
            if message["tool_call_id"] not in pending:
                raise ValueError("unmatched saved tool result")
            pending.remove(message["tool_call_id"])
            if not pending:
                next_role = "assistant"
    if next_role != "user":
        raise ValueError("incomplete saved conversation")


def _function_draft(draft: object) -> None:
    if draft is None:
        return
    record = _record(draft, {"identity", "source", "selected", "name", "description", "parameters",
                             "body", "arguments", "cursor"}, "function draft")
    for name, text in record.items():
        if name != "cursor":
            _text(text, f"function draft {name}")
    _cursor(record["cursor"])


AI_TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


def empty_ai_usage() -> dict:
    return {kind: {"requests": 0, "turns": 0, "accepts": 0, "usage_requests": 0,
                   "manual_accepts": 0, "auto_accepts": 0,
                   **{field: 0 for field in AI_TOKEN_FIELDS},
                   **{field + "_requests": 0 for field in AI_TOKEN_FIELDS}}
            for kind in ("chat", "inline", "utility")}


def _ai_usage(value: object) -> None:
    if not isinstance(value, dict):
        raise ValueError("invalid workspace AI usage")
    for key, stats in value.items():
        _text(key, "AI usage workspace", nonempty=True)
        if isinstance(stats, dict):
            stats.setdefault("utility", empty_ai_usage()["utility"])
        _record(stats, {"chat", "inline", "utility"}, "AI usage workspace")
        for counts in stats.values():
            # Legacy totals cannot tell us how the edits were applied. Leave that remainder unclassified.
            if isinstance(counts, dict) and not ({"manual_accepts", "auto_accepts"} & counts.keys()):
                counts.update(manual_accepts=0, auto_accepts=0)
            _record(counts, set(empty_ai_usage()["chat"]), "AI usage counts")
            if any(type(number) is not int or number < 0 for number in counts.values()):
                raise ValueError("invalid AI usage count")
            if (counts["usage_requests"] > counts["requests"] or counts["turns"] > counts["requests"]
                    or counts["manual_accepts"] + counts["auto_accepts"] > counts["accepts"]
                    or any(counts[field + "_requests"] > counts["usage_requests"]
                           or (not counts[field + "_requests"] and counts[field]) for field in AI_TOKEN_FIELDS)):
                raise ValueError("inconsistent AI usage counts")


def _dbt_projects(projects: object) -> None:
    if not isinstance(projects, dict):
        raise ValueError("invalid dbt projects")
    for key, record in projects.items():
        project = _record(record, {"home", "config", "links"}, "dbt project")
        home = project["home"]
        _text(home, "dbt project home", nonempty=True)
        # Validate the stored identity without touching project files at startup.
        if ("\x00" in home or not Path(home).is_absolute() or os.path.normpath(home) != home
                or os.path.normcase(home) != key):
            raise ValueError("invalid dbt project home")
        # Links may exist before conflicting legacy settings have been resolved.
        if project["config"] is not None:
            config = _record(project["config"], {"profiles_path", "runtime_path", "sources_path"}, "dbt project config")
            for name, value in config.items():
                _text(value, f"dbt project {name}")
        if not isinstance(project["links"], dict):
            raise ValueError("invalid dbt project links")
        for output, source in project["links"].items():
            _text(source, "linked dbt workspace", nonempty=True)
            if not isinstance(output, str) or not re.fullmatch(r"[0-9a-f]{64}", output) or source.startswith("dbt:"):
                raise ValueError("invalid dbt project link")


def _workspace_document(value: object) -> dict:
    if isinstance(value, dict):
        value = {"pages": [], "explorer_tab": "schema", "source_workspaces": {}, "ai_usage": {},
                 "protected_dbt_outputs": {}, "dbt_projects": {}, **value}
    document = _record(value, {
        "version", "document", "document_id", "cursor", "source", "dialect", "sources",
        "active_view", "function_draft", "chats", "history", "pages", "explorer_tab", "source_workspaces", "ai_usage",
        "protected_dbt_outputs", "dbt_projects",
    }, "workspace")
    if type(document["version"]) is not int or document["version"] != 1:
        raise ValueError("unsupported workspace version (expected 1)")
    _ai_usage(document["ai_usage"])
    _dbt_projects(document["dbt_projects"])
    protected = document["protected_dbt_outputs"]
    if not isinstance(protected, dict) or any(not re.fullmatch(r"[0-9a-f]{64}", key) or enabled is not True
                                              for key, enabled in protected.items()):
        raise ValueError("invalid protected dbt outputs")
    if document["document"] is not None:
        _text(document["document"], "workspace document")
    for name in ("document_id", "source", "dialect"):
        _text(document[name], f"workspace {name}")
    if document["dialect"] and document["dialect"] not in {"postgres", "duckdb", "sqlite"}:
        raise ValueError("unsupported workspace dialect")
    if document["explorer_tab"] not in ("schema", "pages", "functions", "agents", "dbt"):
        raise ValueError("invalid explorer tab")
    if not isinstance(document["pages"], list):
        raise ValueError("invalid query pages")
    page_ids: set[str] = set()
    for page in document["pages"]:
        if isinstance(page, dict):
            page.setdefault("description", "")
        fields = {"id", "title", "description", "document", "cursor", "source", "dialect"}
        if isinstance(page, dict) and "pinned" in page:
            fields.add("pinned")
            if type(page["pinned"]) is not bool:
                raise ValueError("invalid query page pin")
        if isinstance(page, dict) and "dbt_views" in page:
            fields.add("dbt_views")
            raw_views = page["dbt_views"]
            names = {"project_dir", "sql", "jinja"}
            optional = {"render_only", "artifact_key", "authored"} & raw_views.keys() if isinstance(raw_views, dict) else set()
            views = _record(raw_views, names | optional, "query page dbt views")
            for name in names:
                _text(views[name], f"query page dbt {name}", nonempty=name == "project_dir")
            if "artifact_key" in views:
                _text(views["artifact_key"], "query page dbt artifact key")
            if "authored" in views:
                _text(views["authored"], "query page authored dbt text")
            if "render_only" in views and type(views["render_only"]) is not bool:
                raise ValueError("invalid query page dbt preview mode")
        if isinstance(page, dict) and "dbt_file" in page:
            fields.add("dbt_file")
            link = _record(page["dbt_file"], {"project_dir", "path", "revision"}, "dbt file page")
            for field, text in link.items():
                _text(text, f"dbt file {field}", nonempty=field != "revision")
            if link["revision"] and not re.fullmatch(r"[0-9a-f]{64}", link["revision"]):
                raise ValueError("invalid dbt file baseline")
        _record(page, fields, "query page")
        for name in ("id", "title", "description", "document", "source", "dialect"):
            _text(page[name], f"query page {name}", nonempty=name == "id")
        if page["id"] in page_ids:
            raise ValueError("duplicate query page identity")
        page_ids.add(page["id"])
        if page["dialect"] and page["dialect"] not in {"postgres", "duckdb", "sqlite"}:
            raise ValueError("unsupported query page dialect")
        _cursor(page["cursor"])
    _cursor(document["cursor"])
    if document["active_view"] not in ("workspace", "function"):
        raise ValueError("invalid workspace view")
    if not isinstance(document["sources"], dict):
        raise ValueError("invalid workspace sources")
    for key, source in document["sources"].items():
        _text(key, "source key", nonempty=True)
        _record(source, {"id", "display", "kind", "path"}, "workspace source")
        for name, text in source.items():
            _text(text, f"workspace source {name}")
        if source["kind"] not in {"postgres-live", "parquet", "d1-live", "disconnected"}:
            raise ValueError("unsupported workspace source kind")
        if source["kind"] == "d1-live" and (not is_d1_key(key) or source["path"]):
            raise ValueError("invalid D1 workspace source")
    _function_draft(document["function_draft"])
    if not isinstance(document["source_workspaces"], dict):
        raise ValueError("invalid source workspaces")
    for key, workspace in document["source_workspaces"].items():
        _text(key, "workspace source key", nonempty=True)
        workspace_fields = {"document_id", "function_draft", "active_view", "dbt_project_dir", "dbt_enabled",
                            "dbt_profiles_path", "dbt_target_override", "dbt_runtime_path", "dbt_sources_path"}
        if isinstance(workspace, dict):
            workspace.setdefault("dbt_project_dir", "")
            # Keep existing configured projects enabled on upgrade; new workspaces opt in.
            workspace.setdefault("dbt_enabled", bool(workspace["dbt_project_dir"]))
            workspace.setdefault("dbt_profiles_path", "")
            workspace.setdefault("dbt_target_override", "")
            workspace.setdefault("dbt_runtime_path", "")
            workspace.setdefault("dbt_sources_path", "")
            if "dbt_dialect" in workspace:
                workspace_fields.add("dbt_dialect")
                if not key.startswith("dbt:") or workspace["dbt_dialect"] not in ("postgres", "duckdb", "sqlite"):
                    raise ValueError("invalid project-only dbt dialect")
            if "open_pages" in workspace:
                workspace_fields.add("open_pages")
                opened = workspace["open_pages"]
                if (not isinstance(opened, list) or any(not isinstance(key, str) or not key.strip() for key in opened)
                        or len(opened) != len(set(opened))):
                    raise ValueError("invalid source workspace open pages")
            if "query_timeout_seconds" in workspace:
                workspace_fields.add("query_timeout_seconds")
                validate_query_timeout(workspace["query_timeout_seconds"])
            if "ai_allow_query_history" in workspace:
                workspace_fields.add("ai_allow_query_history")
                if type(workspace["ai_allow_query_history"]) is not bool:
                    raise ValueError("invalid workspace chat history permission")
            if "native_protected" in workspace:
                workspace_fields.add("native_protected")
                if type(workspace["native_protected"]) is not bool:
                    raise ValueError("invalid native connection protection")
            if "linked_postgres" in workspace:
                workspace_fields.add("linked_postgres")
                _text(workspace["linked_postgres"], "linked PostgreSQL workspace")
            if "dbt_postgres" in workspace:
                workspace_fields.add("dbt_postgres")
                if key.startswith("dbt:") or is_d1_key(key) or document["sources"].get(key, {}).get("kind") == "parquet":
                    raise ValueError("dbt PostgreSQL reference requires a native PostgreSQL workspace")
                reference = _record(workspace["dbt_postgres"], {"profiles_dir", "profile", "target"}, "dbt PostgreSQL reference")
                for name, text in reference.items():
                    _text(text, f"dbt PostgreSQL {name}", nonempty=True)
            if "dbt_preferences" in workspace:
                workspace_fields.add("dbt_preferences")
                prefs = workspace["dbt_preferences"]
                if (not isinstance(prefs, dict) or prefs.keys() - _DBT_PREFERENCE_FIELDS
                        or any(type(choice) is not bool for choice in prefs.values())):
                    raise ValueError("invalid workspace dbt preferences")
            if "trusted_tasks" in workspace:
                workspace_fields.add("trusted_tasks")
                trusted = workspace["trusted_tasks"]
                if (not isinstance(trusted, list) or len(trusted) > 128
                        or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item) for item in trusted)
                        or len(trusted) != len(set(trusted))):
                    raise ValueError("invalid workspace trusted tasks")
            if "repo_formatter_mode" in workspace:
                workspace_fields.add("repo_formatter_mode")
                if workspace["repo_formatter_mode"] not in REPO_FORMATTER_MODE_KEYS:
                    raise ValueError("invalid workspace repo formatter mode")
            if "repo_formatter_executable" in workspace:
                workspace_fields.add("repo_formatter_executable")
                _text(workspace["repo_formatter_executable"], "repo formatter executable")
            if "repo_format_on_autosave" in workspace:
                workspace_fields.add("repo_format_on_autosave")
                if type(workspace["repo_format_on_autosave"]) is not bool:
                    raise ValueError("invalid workspace repo format on autosave setting")
            if "trusted_formatters" in workspace:
                workspace_fields.add("trusted_formatters")
                trusted_fmt = workspace["trusted_formatters"]
                if (not isinstance(trusted_fmt, list) or len(trusted_fmt) > 32
                        or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item) for item in trusted_fmt)
                        or len(trusted_fmt) != len(set(trusted_fmt))):
                    raise ValueError("invalid workspace trusted formatters")
            if "ai_execution_mode" in workspace:
                workspace_fields.add("ai_execution_mode")
                if workspace["ai_execution_mode"] not in AI_EXECUTION_MODES:
                    raise ValueError("invalid workspace AI execution mode")
            if "ai_sandbox_network" in workspace:
                workspace_fields.add("ai_sandbox_network")
                if type(workspace["ai_sandbox_network"]) is not bool:
                    raise ValueError("invalid workspace AI sandbox network setting")
            if "ai_additional_roots" in workspace:
                workspace_fields.add("ai_additional_roots")
                roots = workspace["ai_additional_roots"]
                if (not isinstance(roots, list) or len(roots) > 32
                        or any(not isinstance(item, str) or not item.strip() or len(item) > 4096
                               or any(ord(c) < 32 or ord(c) == 127 for c in item) for item in roots)
                        or len(roots) != len(set(roots))):
                    raise ValueError("invalid workspace AI additional file roots")
            if "ai_isolated_target" in workspace:
                workspace_fields.add("ai_isolated_target")
                iso = workspace["ai_isolated_target"]
                if not isinstance(iso, str) or len(iso) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in iso):
                    raise ValueError("invalid workspace AI isolated validation target")
            if "ai_dbt_target_grants" in workspace:
                workspace_fields.add("ai_dbt_target_grants")
                grants = workspace["ai_dbt_target_grants"]
                if not isinstance(grants, dict) or len(grants) > 64:
                    raise ValueError("invalid workspace AI dbt target grants")
                for tkey, cmds in grants.items():
                    _text(tkey, "dbt target grant key", nonempty=True)
                    if (not isinstance(cmds, list) or len(cmds) > len(POST_AI_HOOKS)
                            or any(not isinstance(cmd, str) or cmd not in POST_AI_HOOKS for cmd in cmds)
                            or len(set(cmds)) != len(cmds)):
                        raise ValueError("invalid workspace AI dbt target grant commands")
        _record(workspace, workspace_fields, "source workspace")
        _text(workspace["dbt_project_dir"], "dbt project directory")
        _text(workspace["dbt_profiles_path"], "dbt profiles path")
        _text(workspace["dbt_target_override"], "dbt target override")
        _text(workspace["dbt_runtime_path"], "dbt runtime path")
        _text(workspace["dbt_sources_path"], "dbt default sources YAML path")
        if type(workspace["dbt_enabled"]) is not bool:
            raise ValueError("invalid workspace dbt setting")
        _text(workspace["document_id"], "source workspace document_id")
        if workspace["active_view"] not in ("workspace", "function"):
            raise ValueError("invalid source workspace view")
        _function_draft(workspace["function_draft"])
        if workspace["function_draft"] is not None and workspace["function_draft"]["source"] != key:
            raise ValueError("function draft belongs to a different source workspace")
    if not isinstance(document["chats"], dict):
        raise ValueError("invalid saved chats")
    for key, chat in document["chats"].items():
        _text(key, "chat key", nonempty=True)
        chat_fields = {
            "messages", "transcript", "input", "turns", "visible",
            "target_key", "title", "status", "status_text", "unread", "selected", "closed",
        }
        if isinstance(chat, dict):
            chat.setdefault("closed", False)
            if "review_digest" in chat:
                chat_fields.add("review_digest")
                _text(chat["review_digest"], "chat review digest")
                if not re.fullmatch(r"[0-9a-f]{64}", chat["review_digest"]):
                    raise ValueError("invalid saved chat review digest")
            for opt_text, limit in (("omp_session_id", 128), ("provider_override", 128), ("model_override", 256)):
                if opt_text in chat:
                    chat_fields.add(opt_text)
                    val = chat[opt_text]
                    if not isinstance(val, str) or len(val) > limit or any(ord(c) < 32 or ord(c) == 127 for c in val):
                        raise ValueError(f"invalid saved chat {opt_text}")
            if "effort" in chat:
                chat_fields.add("effort")
                eff = chat["effort"]
                if eff is not None and (not isinstance(eff, str) or eff not in EFFORT_LEVELS):
                    raise ValueError("invalid saved chat effort option")
        _record(chat, chat_fields, "chat")
        _chat_messages(chat["messages"])
        for field in ("transcript", "input", "target_key", "title", "status_text"):
            _text(chat[field], f"chat {field}")
        if (type(chat["turns"]) is not int or chat["turns"] < 0
                or any(type(chat[field]) is not bool for field in ("visible", "unread", "selected", "closed"))
                or chat["status"] not in ("idle", "working", "error", "cancelled")):
            raise ValueError("invalid saved chat state")
    if not isinstance(document["history"], list):
        raise ValueError("invalid query history")
    for entry in document["history"]:
        if isinstance(entry, dict):
            entry.setdefault("target", "")
        _record(entry, {"at", "source", "dialect", "rows", "ms", "doc", "target"}, "query history entry")
        for field in ("at", "source", "dialect", "doc", "target"):
            _text(entry[field], f"history {field}")
        if entry["dialect"] not in {"postgres", "duckdb", "sqlite"}:
            raise ValueError("unsupported history dialect")
        if type(entry["rows"]) is not int or entry["rows"] < 0:
            raise ValueError("invalid history row count")
        if type(entry["ms"]) not in (int, float) or not 0 <= entry["ms"] < float("inf"):
            raise ValueError("invalid history duration")
    for target, dialect in [(document["source"], document["dialect"]),
                            *((page["source"], page["dialect"]) for page in document["pages"]),
                            *((entry["target"], entry["dialect"]) for entry in document["history"])]:
        source = document["sources"].get(target, {})
        project = (re.fullmatch(r"dbt:[0-9a-f]{64}", target)
                   and document["source_workspaces"].get(target, {}).get("dbt_project_dir")
                   and (not source or source["kind"] == "disconnected" and source["id"] == target and not source["path"]))
        if dialect == "sqlite" and not project and (not is_d1_key(target)
                                                    or source.get("kind", "d1-live") not in {"d1-live", "disconnected"}):
            raise ValueError("SQLite workspace metadata requires a D1 target or a dbt project")
    return document


class _WorkspaceConflict(ValueError):
    """Two writers changed the same durable record since this writer last saw it."""

    resolution = "Undo the conflicting change here or make both versions match, then save again."


class _DeletedPage(_WorkspaceConflict):
    resolution = "To keep your draft, duplicate this page, then delete the old page from Pages."


_ABSENT = object()


def _choose(base, local, remote, label):
    if local == base:
        return remote
    if remote == base or local == remote:
        return local
    raise _WorkspaceConflict(label)


def _merge_records(base, local, remote, label, combine=None, recover=None):
    """Keep disk order, append local creations, and apply explicit deletions only."""
    result = dict(remote)
    for key in dict.fromkeys((*local, *base)):
        before = base.get(key, _ABSENT)
        ours = local.get(key, _ABSENT)
        theirs = remote.get(key, _ABSENT)
        if ours == before:
            continue
        name = f"{label} {key}"
        try:
            if combine is not None and ours is not _ABSENT and theirs is not _ABSENT and theirs != before:
                updated = combine(before, ours, theirs, name)
            else:
                updated = _choose(before, ours, theirs, name)
        except _WorkspaceConflict:
            if recover is None:
                raise
            updated = recover(before, ours, theirs, name)
        if updated is _ABSENT:
            result.pop(key, None)
        else:
            result[key] = updated
    return result


def _merge_page(base, local, remote, label):
    if base is _ABSENT:
        return _choose(base, local, remote, label)
    # A draft and its dialect, linked file and compiled views must travel together.
    content = ("document", "source", "dialect", "dbt_file", "dbt_views")
    def draft(page):
        return {key: page[key] for key in content if key in page}
    def details(page):
        return {key: value for key, value in page.items() if key not in content and key != "cursor"}
    before, ours, theirs = draft(base), draft(local), draft(remote)
    text = _choose(before, ours, theirs, label)
    result = _merge_records(details(base), details(local), details(remote), label)
    cursor = (local if text == ours and (ours != before or local["cursor"] != base["cursor"])
              else remote)["cursor"]
    return {**result, **text, "cursor": cursor}


def _merge_dbt_project(base, local, remote, label):
    # Paths form one reviewed choice. Links to distinct outputs are independent.
    before = {"config": None, "links": {}} if base is _ABSENT else base
    return {
        "home": remote["home"],
        "config": _choose(before["config"], local["config"], remote["config"], label),
        "links": _merge_records(before["links"], local["links"], remote["links"], label),
    }


def _merge_state(base, local, remote, label):
    # Navigation is a bookmark, not a competing draft. The last change wins.
    before = {"function_draft": None, "dbt_project_dir": "", "dbt_profiles_path": "", "dbt_enabled": False,
              "dbt_target_override": "", "dbt_runtime_path": "", "dbt_sources_path": ""} if base is _ABSENT else base
    # Don't apply a concurrent target or legacy path edit to a different checkout.
    if local["dbt_project_dir"] != remote["dbt_project_dir"]:
        for state in (local, remote):
            if state["dbt_project_dir"] == before["dbt_project_dir"] and any(
                state[name] != before[name] for name in ("dbt_target_override", "dbt_profiles_path",
                                                        "dbt_runtime_path", "dbt_sources_path")
            ):
                raise _WorkspaceConflict(label)
    navigation = ("active_view", "document_id", "open_pages")
    def work(record):
        return {k: v for k, v in record.items() if k not in navigation}
    state = _merge_records(work(before), work(local), work(remote), label)
    view = local if local["active_view"] != before.get("active_view") else remote
    state["active_view"] = view["active_view"]
    # Selection and its open stack are one bookmark; never mix two writers' navigation.
    bookmark = local if any(local.get(k) != before.get(k) for k in ("document_id", "open_pages")) else remote
    state["document_id"] = bookmark["document_id"]
    if "open_pages" in bookmark:
        state["open_pages"] = bookmark["open_pages"]
    return state


def _merge_counts(base, local, remote, label):
    before = empty_ai_usage() if base is _ABSENT else base
    result = {}
    for kind, counts in local.items():
        result[kind] = {}
        for key, count in counts.items():
            previous = before[kind][key]
            other = remote[kind][key]
            if min(count, other) < previous:
                raise _WorkspaceConflict(label)
            result[kind][key] = other + count - previous
    return result


def _merge_history(base, local, remote):
    # History is newest first. Distinct runs can have identical entries, so a
    # set union would lose events. Replay only this writer's new prefix.
    added = len(local) - len(base)
    if added >= 0 and local[added:] == base:
        return local[:added] + remote
    return _choose(base, local, remote, "query history")


def _endpoint(page):
    if page is not _ABSENT and (link := page.get("dbt_file")):
        return Path(link["project_dir"]), Path(link["path"])
    return None


@dataclass
class _RecoveredPage:
    draft: dict
    moved: dict | None  # The original ID now belongs to the committed destination.

    def detach(self, page):
        return {**{k: v for k, v in page.items() if k != "dbt_file"},
                "id": self.draft["id"], "title": self.draft["title"]}


def _merge_workspace(base, local, remote, recovered):
    def recover_page(before, ours, page, name):
        old = _endpoint(before)
        moved = old is not None and page is not _ABSENT and _endpoint(page) != old
        if ours is _ABSENT or page is _ABSENT:
            survivor = page if ours is _ABSENT else ours
            if {**before, "cursor": survivor["cursor"]} == survivor:
                return _ABSENT  # cursor movement doesn't undo a deletion
            if page is _ABSENT:
                raise _DeletedPage(name)
            if moved:
                return page  # A stale deletion must not unlink a committed move.
        # A recovered buffer must never autosave to the original dbt project file.
        stale_link = moved and _endpoint(ours) != _endpoint(page)
        losing = ours if stale_link else page
        copy = {k: v for k, v in losing.items() if k != "dbt_file"}
        title = losing["title"] or losing.get("dbt_file", {}).get("path") or "Query"
        recovered.append(_RecoveredPage({**copy, "id": uuid4().hex, "title": f"Recovered: {title}"},
                                        page if stale_link else None))
        return page if stale_link else ours

    before, ours, theirs = ({p["id"]: p for p in doc["pages"]} for doc in (base, local, remote))
    merged_pages = _merge_records(before, ours, theirs, "query page", _merge_page, recover_page)
    merged_pages.update((r.draft["id"], r.draft) for r in recovered)
    result = dict(remote)
    result["pages"] = list(merged_pages.values())
    for field, combine in (("sources", None), ("chats", None), ("source_workspaces", _merge_state),
                           ("ai_usage", _merge_counts), ("protected_dbt_outputs", None),
                           ("dbt_projects", _merge_dbt_project)):
        result[field] = _merge_records(base[field], local[field], remote[field], field, combine)
    result["history"] = _merge_history(base["history"], local["history"], remote["history"])

    # Keep live editors private. On restart use the last writer's navigation,
    # but rehydrate mirrors from the winning records, never its stale buffer.
    selection = local
    page_id = local["document_id"]
    redirected = {r.moved["id"]: r.draft["id"] for r in recovered if r.moved is not None}
    if page_id in redirected:
        selection = {**local, "document_id": redirected[page_id]}
    if redirected:
        result["source_workspaces"] = _redirect_bookmarks(result["source_workspaces"], redirected)
    if page_id not in merged_pages and page_id in ours:
        selection = remote  # another session deleted the local selection
    for key in ("source", "dialect", "document_id", "cursor", "document", "active_view", "explorer_tab"):
        result[key] = selection[key]
    state = result["source_workspaces"].get(result["source"])
    explicit = state is not None and "open_pages" in state
    page = merged_pages.get(state["document_id"] if state is not None and explicit else result["document_id"])
    if state is not None and explicit:
        if page is None or page["source"] != result["source"]:
            page = next((p for key in reversed(state["open_pages"])
                         if (p := merged_pages.get(key)) and p["source"] == result["source"]), None)
        result["document_id"] = page["id"] if page else ""
        if page is None:
            result.update(document=None, cursor=[0, 0])
            result["source_workspaces"][result["source"]] = {**state, "open_pages": []}
    elif page is None and result["document_id"] in before:
        replacement = next((p for p in reversed(result["pages"]) if p["source"] == result["source"]), None)
        result.update(document_id=replacement["id"] if replacement else "",
                      document=replacement["document"] if replacement else "",
                      cursor=replacement["cursor"] if replacement else [0, 0])
    elif page is None and not local["pages"] and not remote["pages"]:
        # Older workspaces can still carry a query in the top-level record only.
        keys = ("source", "dialect", "document_id", "cursor", "document")
        result.update(_choose({k: base[k] for k in keys}, {k: local[k] for k in keys},
                              {k: remote[k] for k in keys}, "query draft"))
    if page is not None:
        result.update({k: page[k] for k in ("document", "cursor", "source", "dialect")})
    state = result["source_workspaces"].get(result["source"])
    if state is not None:
        result["source_workspaces"][result["source"]] = {
            **state, "document_id": result["document_id"], "active_view": result["active_view"]}
        result["function_draft"] = state["function_draft"]
    else:
        result["function_draft"] = _choose(base["function_draft"], local["function_draft"],
                                           remote["function_draft"], "function draft")
    return result


def _redirect_bookmarks(states, redirected):
    result = {}
    for key, state in states.items():
        updated = state
        if state["document_id"] in redirected:
            updated = {**state, "document_id": redirected[state["document_id"]]}
        if any(page in redirected for page in state.get("open_pages", ())):
            updated = {**updated, "open_pages": [redirected.get(page, page) for page in state["open_pages"]]}
        result[key] = updated
    return result


def _empty_workspace() -> dict:
    return {
        "version": 1, "document": None, "document_id": "", "cursor": [0, 0],
        "source": "", "dialect": "", "sources": {}, "active_view": "workspace",
        "function_draft": None, "chats": {}, "history": [],
        "pages": [], "explorer_tab": "schema", "source_workspaces": {}, "ai_usage": {},
        "protected_dbt_outputs": {}, "dbt_projects": {},
    }


class WorkspaceStore(_JSONStore):
    """Autosaved drafts and histories; never executable state or credentials."""

    _lock_timeout = 0.5  # Let ordinary concurrent autosaves take turns.

    def __init__(self, data_dir: Path | None = None) -> None:
        super().__init__(data_dir, "workspace", _empty_workspace(), _workspace_document)
        self._local_base: dict | None = None
        self._recovery: _JSONStore | None = None
        self._recovered_pages: list[_RecoveredPage] = []

    def _decode(self, data: bytes) -> dict:
        try:
            return super()._decode(data)
        except TypeError as exc:
            # Even syntactically valid JSON can put a list in an enum field.
            raise ValueError("invalid workspace field type") from exc

    @contextmanager
    def guard_project_files(self, home: str, paths: tuple[str, ...], pages: list[dict], *,
                            folders: tuple[str, ...] = ()):
        """Exclude other publishers from endpoint approval through link publication."""
        if self.error:
            raise ValueError(self.error)
        root = Path(home)
        endpoints = {(root, Path(path)) for path in paths}
        prefixes = tuple(Path(folder) for folder in folders)
        folded_prefixes = tuple(Path(folder.casefold()) for folder in folders)

        def matches(page):
            endpoint = _endpoint(page)
            if endpoint is None or endpoint[0] != root:
                return False
            if endpoint in endpoints:
                return True
            if not prefixes:
                return False
            rel = endpoint[1]
            rel_folded = Path(rel.as_posix().casefold())
            return (any(rel.is_relative_to(prefix) for prefix in prefixes)
                    or any(rel_folded.is_relative_to(prefix) for prefix in folded_prefixes))

        def affected(inventory):
            return {p["id"]: (p["dbt_file"], p["document"], p.get("dbt_views"), p["source"], p["dialect"])
                    for p in inventory if matches(p)}

        with self._writer_lock():
            current = self._read()
            if current is None:
                if self._snapshot is not None:
                    raise ValueError(f"Workspace removed outside this session at {self.path}. "
                                     "Restore it before changing project files.")
                durable = []
            else:
                durable = self._latest_workspace(current)["pages"]
            if affected(durable) != affected(pages):
                raise ValueError("A linked page for a reviewed file changed in another workspace session. "
                                 "Reopen the workspace and review the file change again.")
            yield

    def _latest_workspace(self, current: bytes) -> dict:
        try:
            return self._decode(current)
        except (ValueError, RecursionError):
            raise ValueError(f"Invalid workspace changed outside this session at {self.path}. "
                             "Nothing was overwritten; repair the file and retry.") from None

    def _for_disk(self, document: dict, current: bytes | None) -> dict:
        if current == self._snapshot and self._local_base is None:
            return document
        if current is None:
            raise ValueError(f"Workspace removed outside this session at {self.path}. "
                             "Restore the file before retrying; your draft is still open.")
        remote = self._latest_workspace(current)
        base = self._local_base
        if base is None:
            base = self._decode(self._snapshot) if self._snapshot is not None else _empty_workspace()
        if remote == base:
            return document
        return self._validate(_merge_workspace(base, document, remote, self._recovered_pages))

    def save(self, document: dict) -> None:
        self._recovered_pages = []
        try:
            diverged = self._save(document)
        except _WorkspaceConflict as exc:
            if self._recovery is None:
                folder = self.path.parent / f"workspace-recovery-{uuid4().hex}"
                self._recovery = _JSONStore(folder, "workspace", _empty_workspace(), _workspace_document)
            self._recovery._save(document)
            raise ValueError(f"Conflicting edits to {exc}. Shared workspace unchanged at {self.path}. "
                             f"Your local workspace is saved at {self._recovery.path}. "
                             f"{exc.resolution}") from None
        # The caller still sees its own editor snapshot. On *every* later save
        # diff against that snapshot, not against the merged bytes it never saw.
        self._local_base = deepcopy(self.document) if diverged else None

    def include_recovered_pages(self, workspace: dict) -> dict:
        """Adopt recovery identities without losing changes staged during this save."""
        recovered = self._recovered_pages
        if not recovered:
            return workspace
        self._recovered_pages = []
        moved = {r.moved["id"]: r for r in recovered if r.moved is not None}
        redirected = {key: r.draft["id"] for key, r in moved.items()}

        def adopt(document):
            pages = []
            missing = set(moved)
            for page in document["pages"]:
                if (conflict := moved.get(page["id"])) is not None:
                    pages.extend((conflict.moved, conflict.detach(page)))
                    missing.remove(page["id"])
                else:
                    pages.append(page)
            # Closing a stale editor during publication deletes its draft only.
            pages.extend(moved[key].moved for key in missing)
            pages.extend(r.draft for r in recovered if r.moved is None)
            return {**document, "pages": pages,
                    "document_id": redirected.get(document["document_id"], document["document_id"]),
                    "source_workspaces": _redirect_bookmarks(document["source_workspaces"], redirected)}

        self.document = adopt(self.document)
        self._local_base = deepcopy(self.document)
        return adopt(workspace)
