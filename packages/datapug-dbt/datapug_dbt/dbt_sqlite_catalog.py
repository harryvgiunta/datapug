"""Bounded, read-only metadata for a single-file SQLite dbt project.

This is not an execution adapter: no connection escapes these catalog reads.
"""
from __future__ import annotations

import ntpath
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from time import monotonic

from datapug_dbt.dbt import DbtError, _literal, _yaml
from datapug_dbt.dbt_profiles import DbtTarget, _profile_bytes, _profile_stamp
from datapug.sql import ColumnDef, ForeignKey, relation_name

_MAX_TABLES = 2000  # Same relation budget as D1 metadata discovery.
_MAX_COLUMNS = 2000
_MAX_TOTAL_COLUMNS = 100_000
_MAX_FOREIGN_KEY_COLUMNS = 100_000
_MAX_METADATA_BYTES = 50_000_000
_MAX_VALUE_BYTES = 1_000_000
_MAX_SECONDS = 30.0
_OUTPUT_KEYS = {"type", "database", "schema", "threads", "schemas_and_paths", "schema_directory"}
_ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_CHANGED = "The SQLite project database or dbt profile changed. Refresh the project schema and try again."
_PATH_ERROR = ("SQLite schema discovery requires an existing regular database file inside the project. "
               "Use a literal main path without traversal, symlinks or junctions in profiles.yml.")
_PROFILE_ERROR = ("SQLite schema discovery requires a literal SQLite target with schema: main, one "
                  "schemas_and_paths entry named main, and a project-local schema_directory. "
                  "Remove extensions and other connection options from this target in profiles.yml.")
_JOURNAL_ERROR = ("SQLite schema discovery requires a closed, checkpointed database without journal, WAL or SHM files. "
                  "Finish the database writer and use DELETE journal mode, then Refresh the project schema.")
_LIMIT_ERROR = "SQLite schema exceeds the metadata discovery limit. Reduce the project catalog before refreshing."


@dataclass(frozen=True)
class SQLiteCatalogIdentity:
    root: Path
    root_file_id: tuple[int, int]
    target: DbtTarget
    profile_stamp: tuple[int, ...]
    database_path: Path
    database_stamp: tuple[int, ...]
    database_header: bytes = field(repr=False)


@dataclass(frozen=True)
class SQLiteCatalog:
    datasets: dict[str, dict]
    default_schema: str
    server_version: str
    identity: SQLiteCatalogIdentity


def _unlinked(path: Path) -> Path:
    if ".." in path.parts:
        raise DbtError(_PATH_ERROR)
    path = path.absolute()
    if any(part.is_symlink() or part.is_junction() for part in (path, *path.parents)):
        raise DbtError(_PATH_ERROR)
    return path


def _local_path(root: Path, value: object) -> Path:
    if not _literal(value) or not value.isprintable():
        raise DbtError(_PROFILE_ERROR)
    path = Path(value)
    if any(ntpath.isreserved(part) for part in path.parts if part != path.anchor):
        raise DbtError(_PATH_ERROR)
    path = _unlinked(root / path)
    if not path.is_relative_to(root):
        raise DbtError(_PATH_ERROR)
    return path


def sqlite_catalog_identity(root: Path, target: DbtTarget) -> SQLiteCatalogIdentity:
    """Resolve and validate catalog identity without opening SQLite.

    Compare with ``catalog.identity`` immediately before publishing a background
    read; a changed target, profile or file must discard that result. Callers
    must also check their workspace/request generation, including target removal.
    """
    try:
        root = _unlinked(Path(root))
        if not root.is_dir():
            raise DbtError(_PATH_ERROR)
        root_info = root.stat()
        if target.adapter != "sqlite":
            raise DbtError(_PROFILE_ERROR)
        profile = _unlinked(target.profiles_dir / "profiles.yml")
        if not stat.S_ISREG(profile.stat().st_mode):
            raise DbtError(_PROFILE_ERROR)
        profile_stamp = _profile_stamp(profile)
        content = _profile_bytes(profile)
        if sha256(content).digest() != target.profile_revision:
            raise DbtError(_CHANGED)
        try:
            data = _yaml(content.decode("utf-8-sig"), profile)
            output = data[target.profile]["outputs"][target.name]
        except (KeyError, TypeError, ValueError, RecursionError):
            raise DbtError(_PROFILE_ERROR) from None
        if (not isinstance(output, dict) or output.keys() - _OUTPUT_KEYS
                or output.get("type") != "sqlite" or output.get("schema") != "main"
                or target.schema != "main" or not _literal(output.get("database"))
                or not output["database"].isprintable() or output["database"] != target.database
                or "threads" in output and (type(output["threads"]) is not int or output["threads"] < 1)):
            raise DbtError(_PROFILE_ERROR)
        paths = output.get("schemas_and_paths")
        if not isinstance(paths, dict) or set(paths) != {"main"}:
            raise DbtError(_PROFILE_ERROR)
        directory = _local_path(root, output.get("schema_directory"))
        if not directory.is_dir():
            raise DbtError(_PATH_ERROR)
        database = _local_path(root, paths["main"])
        if not stat.S_ISREG(database.stat().st_mode):
            raise DbtError(_PATH_ERROR)
        database_stamp = _profile_stamp(database)
        # immutable=1 prevents even WAL shared-memory creation. Do not use it
        # on WAL or journal-backed state: that could hide committed schema/data.
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = database.with_name(database.name + suffix)
            if sidecar.exists() or sidecar.is_symlink() or sidecar.is_junction():
                raise DbtError(_JOURNAL_ERROR)
        with database.open("rb") as handle:
            header = handle.read(100)
        if len(header) != 100 or header[:16] != b"SQLite format 3\x00":
            raise DbtError("Cannot inspect the SQLite schema. Choose a valid SQLite project database and Refresh.")
        if header[18:20] != b"\x01\x01":
            raise DbtError(_JOURNAL_ERROR)
        if _profile_stamp(profile) != profile_stamp or _profile_stamp(database) != database_stamp:
            raise DbtError(_CHANGED)
        return SQLiteCatalogIdentity(root, (root_info.st_dev, root_info.st_ino), target,
                                     profile_stamp, database, database_stamp, header)
    except (OSError, RuntimeError, UnicodeError):
        raise DbtError(_PATH_ERROR) from None


class _Budget:
    def __init__(self) -> None:
        self.deadline = monotonic() + _MAX_SECONDS
        self.bytes = 0

    def check(self) -> None:
        if monotonic() >= self.deadline:
            raise DbtError("SQLite metadata discovery timed out. Finish database work and Refresh the project schema.")

    def rows(self, connection: sqlite3.Connection, sql: str, parameters: tuple, limit: int) -> list[tuple]:
        self.check()
        with closing(connection.execute(sql, parameters)) as cursor:
            rows = cursor.fetchmany(limit + 1)
        self.check()
        if len(rows) > limit:
            raise DbtError(_LIMIT_ERROR)
        for row in rows:
            self.bytes += sum(len(value.encode("utf-8")) if isinstance(value, str) else 8 for value in row)
        if self.bytes > _MAX_METADATA_BYTES:
            raise DbtError(_LIMIT_ERROR)
        return rows


def read_sqlite_catalog(root: Path, target: DbtTarget) -> SQLiteCatalog:
    """Read only main's tables/views, columns and paired foreign keys.

    Returns ordinary DataSource dataset metadata (qualified keys, rows=None),
    never a DataSource or a native execution connection. Any failed or bounded
    read raises a safe DbtError instead of publishing a partial catalog.
    """
    budget = _Budget()
    identity = sqlite_catalog_identity(root, target)
    budget.check()
    try:
        with closing(sqlite3.connect(identity.database_path.as_uri() + "?mode=ro&immutable=1",
                                     uri=True, timeout=0)) as connection:
            connection.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, False)
            connection.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            connection.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_VALUE_BYTES)
            connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, _MAX_VALUE_BYTES)
            connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, _MAX_COLUMNS)
            connection.set_progress_handler(lambda: int(monotonic() >= budget.deadline), 1000)
            tables = budget.rows(connection,
                                 "SELECT name, type FROM main.sqlite_schema "
                                 "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
                                 "ORDER BY name LIMIT ?", (_MAX_TABLES + 1,), _MAX_TABLES)
            datasets, primary_keys, pending = {}, {}, {}
            column_count = foreign_key_count = 0
            for name, kind in tables:
                columns = budget.rows(connection,
                                      'SELECT cid, name, type, pk, hidden FROM pragma_table_xinfo(?, \'main\') LIMIT ?',
                                      (name, _MAX_COLUMNS + 1), _MAX_COLUMNS)
                if not columns:
                    raise DbtError("SQLite relation columns could not be inspected. Repair the table or view and Refresh.")
                column_count += len(columns)
                if column_count > _MAX_TOTAL_COLUMNS:
                    raise DbtError(_LIMIT_ERROR)
                key = relation_name("main", name)
                datasets[key] = {"columns": tuple(ColumnDef(column[1], column[2]) for column in columns if column[4] != 1),
                                 "doc": "", "rows": None, "foreign_keys": (), "kind": kind, "temp": False}
                primary_keys[name.translate(_ASCII_FOLD)] = tuple(
                    column[1] for column in sorted(columns, key=lambda column: column[3]) if column[3])
                if kind == "table":
                    keys = budget.rows(connection,
                                       'SELECT id, seq, "table", "from", "to" '
                                       'FROM pragma_foreign_key_list(?, \'main\') LIMIT ?',
                                       (name, _MAX_FOREIGN_KEY_COLUMNS + 1), _MAX_FOREIGN_KEY_COLUMNS)
                    foreign_key_count += len(keys)
                    if foreign_key_count > _MAX_FOREIGN_KEY_COLUMNS:
                        raise DbtError(_LIMIT_ERROR)
                    pending[key] = keys
            for key, entries in pending.items():
                grouped = {}
                for entry in sorted(entries, key=lambda entry: (entry[0], entry[1])):
                    grouped.setdefault(entry[0], []).append(entry)
                foreign_keys = []
                for group in grouped.values():
                    referenced = group[0][2]
                    target_columns = tuple(entry[4] for entry in group)
                    if all(column is None for column in target_columns):
                        target_columns = primary_keys.get(referenced.translate(_ASCII_FOLD), ())
                    # SQLite permits dangling references. Do not invent columns
                    # when an implicit referenced primary key cannot be resolved.
                    if len(target_columns) != len(group) or any(column is None for column in target_columns):
                        continue
                    foreign_keys.append(ForeignKey(tuple(entry[3] for entry in group),
                                                   relation_name("main", referenced), target_columns))
                datasets[key]["foreign_keys"] = tuple(foreign_keys)
                budget.check()
    except sqlite3.Error:
        budget.check()
        raise DbtError("Cannot inspect the complete SQLite schema. Check the database and its views, "
                       "finish database work, then Refresh; metadata size limits also apply.") from None
    if sqlite_catalog_identity(root, target) != identity:
        raise DbtError(_CHANGED)
    budget.check()
    return SQLiteCatalog(datasets, "main", sqlite3.sqlite_version, identity)
