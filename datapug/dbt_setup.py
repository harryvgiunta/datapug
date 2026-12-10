"""Plan and publish credential-free dbt projects for native sources and examples."""
from __future__ import annotations

import ntpath
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import yaml

from datapug.dbt import DbtError, _linked, _literal, _relative
from datapug.dbt_profiles import postgres_profile_output
from datapug.engine import DataSource
from datapug.pagila_sqlite import PAGILA_SQLITE_SHA256, PAGILA_SQLITE_SIZE, SQLITE_UV_ARGS
from datapug.sql import quote_identifier, relation_parts


@dataclass(frozen=True)
class SetupTarget:
    label: str
    source_kind: str
    profile_help: str


TARGETS = {
    "postgres": SetupTarget("PostgreSQL", "postgres-live",
                            "External dbt uses dbt-postgres and an environment-based profile template. "
                            "Choose a development schema for dbt outputs, separate from upstream tables."),
    "duckdb": SetupTarget("DuckDB · local Parquet", "parquet",
                          "External dbt uses dbt-duckdb with a local Parquet source and an in-memory profile. "
                          "The Parquet file will not be copied or changed."),
    "d1": SetupTarget("Cloudflare D1 · SQLite SQL", "d1-live",
                      "DataPug connects to the remote D1 database. No external profile is generated: "
                      "a D1-capable dbt adapter is required. dbt-sqlite does not connect to Cloudflare D1."),
}
PAGILA_PROJECT = "pagila_analytics"
_PAGILA_DB = "pagila.sqlite3"
MATERIALIZATIONS = {"view": "Views · read current source data", "table": "Tables · rebuild to refresh the snapshot"}
CHECKS = {"summary": "Check that the summary returns one valid count",
          "nonempty": "Also require the input to contain rows"}


@dataclass(frozen=True)
class SetupInput:
    schema: str
    identifier: str
    columns: tuple[str, ...] = ()
    parquet: Path | None = None


def _identifier(value: str) -> bool:
    return _literal(value) and all(char.isprintable() for char in value)


def setup_inputs(source: DataSource) -> dict[str, SetupInput]:
    """Use catalog metadata only; never copy connection settings or sample rows."""
    if source.kind == "parquet":
        entry = source.datasets.get("data", {})
        return {"data": SetupInput("main", "data", tuple(
            col.name for col in entry.get("columns", ()) if _identifier(col.name)), Path(source.connection_key))}
    selections = {}
    for name, entry in source.datasets.items():
        if entry.get("temp"):
            continue
        parts = relation_parts(name, dialect=source.dialect)
        if not parts or not all(map(_identifier, parts)):
            continue
        if source.kind == "postgres-live" and len(parts) == 2:
            schema, identifier = parts
        elif source.kind == "d1-live" and len(parts) == 1:
            schema, identifier = "main", parts[0]
        else:
            continue
        selections[name] = SetupInput(schema, identifier, tuple(
            col.name for col in entry.get("columns", ()) if _identifier(col.name)))
    return selections


_FileID = tuple[int, int]


def _identity(info: os.stat_result) -> _FileID:
    return info.st_dev, info.st_ino


def _directory_id(path: Path) -> _FileID:
    if any(_linked(part) for part in (path, *path.parents)):
        raise DbtError("Use a real directory, not a symlink or junction.")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise DbtError(f"Not a directory: {path}")
    return _identity(info)


@dataclass(frozen=True)
class SetupDirectory:
    path: Path
    parent_id: _FileID
    existing_id: _FileID | None


def setup_directory(folder: str | Path) -> SetupDirectory:
    """Snapshot an empty or not-yet-created local directory without writing."""
    raw = str(folder).strip()
    if not raw or raw.startswith(("//", "\\\\")) or "://" in raw:
        raise DbtError("Choose an empty or new local project directory.")
    try:
        path = Path(raw).expanduser().absolute()
        if any(part == ".." or ntpath.isreserved(part) for part in path.parts[1:]):
            raise DbtError("The project directory cannot contain traversal or reserved names.")
        parent_id = _directory_id(path.parent)
        try:
            existing_id = _directory_id(path)
        except FileNotFoundError:
            existing_id = None
        if existing_id is not None and next(path.iterdir(), None) is not None:
            raise DbtError("Choose an empty directory. Setup will not merge with existing files.")
    except DbtError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise DbtError("Choose a local directory with an existing, accessible parent.") from exc
    return SetupDirectory(path, parent_id, existing_id)


def _setup_identifier(value: str, label: str) -> str:
    name = value.strip()
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", name) or ntpath.isreserved(name):
        raise DbtError(f"{label} must start with a lowercase letter and use at most 48 lowercase letters, digits or underscores.")
    return name


def setup_name(value: str, label: str) -> str:
    from dbt.contracts.project import BANNED_PROJECT_NAMES

    name = _setup_identifier(value, label)
    if name in BANNED_PROJECT_NAMES:
        raise DbtError(f"{name!r} is reserved by dbt. Choose a different project name.")
    return name


@dataclass(frozen=True)
class ScaffoldBinary:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class DbtScaffold:
    directory: SetupDirectory
    files: tuple[tuple[str, str], ...]
    binaries: tuple[ScaffoldBinary, ...] = ()


def _yaml_text(data: dict) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120)


def _profile(target: str, project: str) -> str:
    if target == "postgres":
        output = postgres_profile_output(project)
    elif target == "sqlite":
        output = {"type": "sqlite", "database": "pagila", "schema": "main", "threads": 1,
                  "schemas_and_paths": {"main": _PAGILA_DB}, "schema_directory": "."}
    else:
        output = {"type": "duckdb", "path": ":memory:", "schema": "main", "threads": 1}
    return _yaml_text({project: {"target": "dev", "outputs": {"dev": output}}})


def _verification(target: str, project: str) -> str:
    if target == "d1":
        setup = f"""This project targets **remote Cloudflare D1** using SQLite SQL. DataPug links it
to your D1 source and can browse and edit the files without a dbt adapter.
No D1 adapter or executable profile is provided. A local SQLite file and
`dbt-sqlite` are not substitutes for Cloudflare D1.

Only proceed with the commands below if you have a dbt adapter that explicitly
supports remote D1 and a compatible dbt Core version. Follow that adapter's
instructions to create a private profile named `{project}` with target `dev`,
point it at the actual Cloudflare account and D1 database, and supply the API
token through the adapter's secure external configuration. Check how it maps
the SQLite `main` namespace to D1 and which materializations/tests it supports.
Without such an adapter, use the DataPug workspace for authoring; these dbt
commands cannot verify the project against D1.
"""
    else:
        adapter = "dbt-postgres" if target == "postgres" else "dbt-duckdb"
        setup = f"""Install `{adapter}` with a compatible dbt Core version in your external dbt
environment. Copy `profiles.yml.example` to `profiles.yml` in a private
profiles directory **outside this project** (or add its `{project}` entry to
your existing profile without replacing other entries). DataPug does not
export keyring credentials to dbt.
"""
        if target == "postgres":
            setup += f"""
Set `DBT_PG_HOST`, `DBT_PG_USER`, `DBT_PG_DATABASE` and `DBT_PG_SSLMODE` to match
the PostgreSQL connection. `DBT_PG_PORT` defaults to 5432. Supply
`DBT_ENV_SECRET_PG_PASSWORD` through your external secret manager or private
process environment, not a file or chat. Use a dedicated development schema
(`DBT_PG_SCHEMA`, default `dbt_{project}`) and a role that can read the
upstream relation and create models in that schema.
"""
        else:
            setup += """
`models/sources.yml` points at the selected local Parquet file. Update its
external location if the file moves. Use `dbt build` in one invocation:
this profile's in-memory models do not persist across invocations.
"""
    return f"""# {project}

{setup.strip()}

From the project directory, replace `<profiles-directory>` with the private
profiles directory. Set **Path to dbt Profiles** in **Workspace Settings** to
that directory if it is not discovered automatically. Leave **Workspace Default
Target Override** blank to use the profile default. Review the models and choose
a development target where creating or replacing the named model relations is
safe. `debug` checks the connection; `parse` checks project structure; `build`
creates models and runs tests.

```sh
dbt debug --profiles-dir "<profiles-directory>" --profile {project} --target dev
dbt parse --profiles-dir "<profiles-directory>" --profile {project} --target dev
dbt build --profiles-dir "<profiles-directory>" --profile {project} --target dev --target-path target/dev --write-json
```

Project setup writes local files and links a DataPug source. It does not run dbt
or execute the starter SQL.
"""


def _sqlite_readme() -> str:
    tool = " ".join(("uv", *SQLITE_UV_ARGS))
    return f"""# {PAGILA_PROJECT}

This is the SQLite edition of the PostgreSQL Pagila example. `stg_film` reads
`main.film`; `pagila_analytics_row_count` counts its rows. Two SQL tests check
that the count is valid and that `film_id` is unique and non-null.

`{_PAGILA_DB}` is your writable copy. The credential-free `profiles.yml` uses
that file for both input tables and output views. No Docker, PostgreSQL server
or cloud account is needed. Setup does not execute SQL or install the adapter.

In DataPug, close this file with **Alt+W** and run
`select count(*) as films from main.film` with **Ctrl+Enter**. The result is 1000
before any models have been built. On first use, `uv` may download the SQLite
adapter and its Python runtime.

To build the project, choose **Run** from this README. The build selection is
already filled in. Choose **Preview nodes**, then **Run selection** to create
both views and run both tests. Or open `tests/valid_row_count.sql` and press **F5**
to build its upstream models and run that test immediately. Follow it in **Runs**.
Use **Test file** to check the already-built models without rebuilding them.
To inspect the test query itself, press **Shift+Enter** in its SQL editor.
Results shows the failing rows (none when the count is valid); no models are built.

For the same build from a terminal, start **in this project directory**:
dbt-sqlite resolves relative database paths from the working directory.

```sh
{tool} debug --profiles-dir .
{tool} parse --profiles-dir .
{tool} build --profiles-dir . --target-path target/dev
```

The profile defaults to `dev`. In DataPug, use this directory as the **Path to
dbt Profiles**; leave the target override blank. Build changes only this local
database and writes artifacts under `target/dev`.

## Sample data license

The database is adapted from [Pagila v3.1.0](https://github.com/devrimgunduz/pagila/tree/fef9675714cfba1756df4719b5e36075a7ddf90e).
The full [upstream license and copyright notice](PAGILA-LICENSE.txt) accompanies this copy.
"""


def _plan_pagila(folder: str, target: str, upstream: SetupInput) -> DbtScaffold:
    return _plan_scaffold(folder, PAGILA_PROJECT, target, upstream, model="stg_film",
                          materialization="view", check="summary", key="film_id")


def plan_pagila_postgres(folder: str, upstream: SetupInput) -> DbtScaffold:
    return _plan_pagila(folder, "postgres", upstream)


def plan_pagila_sqlite(folder: str) -> DbtScaffold:
    return _plan_pagila(folder, "sqlite", SetupInput("main", "film", ("film_id",)))


def plan_scaffold(folder: str, project: str, target: str, upstream: SetupInput, *,
                  model: str, materialization: str, check: str, key: str = "") -> DbtScaffold:
    if target not in TARGETS:
        raise DbtError("Choose a supported native target.")
    return _plan_scaffold(folder, project, target, upstream, model=model, materialization=materialization,
                          check=check, key=key)


def _plan_scaffold(folder: str, project: str, target: str, upstream: SetupInput, *,
                   model: str, materialization: str, check: str, key: str) -> DbtScaffold:
    project = setup_name(project, "Project name")
    model = _setup_identifier(model, "Staging model name")
    if materialization not in MATERIALIZATIONS or check not in CHECKS:
        raise DbtError("Choose a supported target, model materialization and starter check.")
    summary = f"{project}_row_count"
    if len({model, summary, upstream.identifier.casefold()}) < 3:
        raise DbtError("Use distinct names for the staging model, row count model and upstream relation.")
    if not all(map(_identifier, (upstream.schema, upstream.identifier))) or (
        key and (not _identifier(key) or key not in upstream.columns)
    ):
        raise DbtError("Choose a supported relation and key column from the source.")
    if target == "d1" and upstream.schema != "main":
        raise DbtError("A Cloudflare D1 input must belong to the linked database's main namespace.")
    table: dict[str, Any] = {"name": "records", "identifier": upstream.identifier}
    if target == "duckdb":
        path = upstream.parquet
        if ((upstream.schema, upstream.identifier) != ("main", "data")
                or path is None or not path.is_absolute() or not path.is_file()
                or path.suffix.lower() not in {".parquet", ".pq"} or not _identifier(path.as_posix())
                or path.as_posix().startswith("//") or any(char in path.as_posix() for char in "*?[]")
                or _linked(path)):
            raise DbtError("Choose an existing local Parquet file without glob or Jinja markers in its path.")
        # String.Template protects literal braces; SQL quoting and $$ escape the path.
        literal = path.as_posix().replace("'", "''").replace("$", "$$")
        table["config"] = {"external_location": f"read_parquet('{literal}')", "formatter": "template"}

    config = {"name": project, "version": "1.0.0", "config-version": 2, "profile": project,
              "model-paths": ["models"], "test-paths": ["tests"], "clean-targets": ["target", "dbt_packages"],
              "models": {project: {"+materialized": materialization}}}
    sources = {"version": 2, "sources": [{"name": "raw_input", "schema": upstream.schema,
                "quoting": {"schema": True, "identifier": True}, "tables": [table]}]}
    properties = {"version": 2, "models": [
        {"name": model, "description": "Starter staging model over the selected input."},
        {"name": summary, "description": "One row with the number of staged input rows.",
         "columns": [{"name": "row_count", "description": "Number of rows in the staging model."}]},
    ]}
    ignored = "/target/\n/logs/\n/dbt_packages/\nprofiles.yml\nprofiles.yaml\n"
    if target == "sqlite":
        ignored += f"/{_PAGILA_DB}*\n/.user.yml\n"
    files = [
        ("dbt_project.yml", _yaml_text(config)),
        (".gitignore", ignored),
        ("models/sources.yml", _yaml_text(sources)),
        (f"models/{model}.sql", "select *\nfrom {{ source('raw_input', 'records') }}\n"),
        (f"models/{summary}.sql", f"select count(*) as row_count\nfrom {{{{ ref('{model}') }}}}\n"),
        ("models/properties.yml", _yaml_text(properties)),
        ("tests/valid_row_count.sql", (
            f"select count(*) as failing_count\nfrom {{{{ ref('{summary}') }}}}\n"
            "having count(*) <> 1 or count(row_count) <> 1 or min(row_count) < 0\n"
        )),
    ]
    if check == "nonempty":
        files.append(("tests/nonempty_input.sql", f"select row_count\nfrom {{{{ ref('{summary}') }}}}\nwhere row_count = 0\n"))
    if key:
        column = "staged." + quote_identifier(key)
        files.append(("tests/valid_input_key.sql", f"select {column} as failing_key\n"
                      f"from {{{{ ref('{model}') }}}} as staged\ngroup by {column}\n"
                      f"having {column} is null or count(*) > 1\n"))
    if target == "sqlite":
        license_text = Path(__file__).with_name("PAGILA-LICENSE.txt").read_text(encoding="utf-8")
        files.extend([("profiles.yml", _profile(target, project)), ("README.md", _sqlite_readme()),
                      ("PAGILA-LICENSE.txt", license_text)])
        database = ScaffoldBinary(_PAGILA_DB, PAGILA_SQLITE_SIZE, PAGILA_SQLITE_SHA256)
        return DbtScaffold(setup_directory(folder), tuple(files), (database,))
    if target != "d1":
        files.append(("profiles.yml.example", _profile(target, project)))
    files.append(("README.md", _verification(target, project)))
    return DbtScaffold(setup_directory(folder), tuple(files))


def _stage_binary(item: Path, source: Path | bytes, spec: ScaffoldBinary) -> None:
    mismatch = f"{spec.name} does not match the expected size and SHA-256."
    if isinstance(source, bytes):
        if len(source) != spec.size or sha256(source).hexdigest() != spec.sha256:
            raise DbtError(mismatch)
        item.write_bytes(source)
        return
    if _linked(source) or not source.is_file():
        raise DbtError(f"Choose a regular local file for {spec.name}.")
    digest = sha256()
    with source.open("rb") as src, item.open("xb") as dst:
        if os.fstat(src.fileno()).st_size != spec.size:
            raise DbtError(mismatch)
        size = 0
        while chunk := src.read(256 * 1024):
            size += len(chunk)
            if size > spec.size:
                raise DbtError(mismatch)
            digest.update(chunk)
            dst.write(chunk)
        if size != spec.size or digest.hexdigest() != spec.sha256:
            raise DbtError(mismatch)


def write_scaffold(plan: DbtScaffold, *, binary_sources: Mapping[str, Path | bytes] | None = None) -> None:
    """Publish new files exclusively; roll back our own writes on failure."""
    root = plan.directory.path
    sources = binary_sources or {}
    if sources.keys() != {spec.name for spec in plan.binaries}:
        raise DbtError("Supply a data file for each binary in the scaffold, and no others.")
    if setup_directory(root) != plan.directory:
        raise DbtError("The project directory changed. Check the destination and try again.")
    created_dirs: dict[Path, _FileID] = {}
    published: list[tuple[Path, _FileID, int, str]] = []
    directories = {root.parent: plan.directory.parent_id}

    def check_dir(path: Path) -> None:
        while path in directories:
            if _directory_id(path) != directories[path]:
                raise DbtError("The project directory changed during creation.")
            if path == root.parent:
                break
            path = path.parent

    def make_dir(path: Path) -> None:
        check_dir(path.parent)
        path.mkdir()
        directories[path] = created_dirs[path] = _directory_id(path)

    try:
        if plan.directory.existing_id is None:
            make_dir(root)
        else:
            directories[root] = plan.directory.existing_id
        check_dir(root)
        with TemporaryDirectory(dir=root, prefix=".datapug-setup-") as temp:
            staged = []
            for index, (name, text) in enumerate(plan.files):
                # Only scaffold creation can publish its credential-free profile; project editors cannot.
                destination = root / (Path(name) if name == "profiles.yml" else _relative(name))
                data = text.encode("utf-8")
                item = Path(temp) / str(index)
                item.write_bytes(data)
                staged.append((item, destination, len(data), sha256(data).hexdigest()))
            for spec in plan.binaries:
                destination = root / _relative(spec.name)
                item = Path(temp) / str(len(staged))
                _stage_binary(item, sources[spec.name], spec)
                staged.append((item, destination, spec.size, spec.sha256))
            for item, destination, size, digest in staged:
                parent = root
                for name in destination.relative_to(root).parts[:-1]:
                    parent /= name
                    if parent not in directories:
                        make_dir(parent)
                check_dir(parent)
                identity = _identity(item.lstat())
                os.link(item, destination)  # Never replaces even a late collision.
                published.append((destination, identity, size, digest))
    except (DbtError, OSError) as exc:
        leftovers = []
        for path, identity, size, digest in reversed(published):
            try:
                check_dir(path.parent)
                info = path.lstat()
                if _identity(info) != identity or info.st_size != size:
                    raise DbtError("A published file was changed externally.")
                with path.open("rb") as src:
                    if file_digest(src, "sha256").hexdigest() != digest:
                        raise DbtError("A published file was changed externally.")
                path.unlink()
            except FileNotFoundError:
                continue
            except (DbtError, OSError):
                leftovers.append(path.relative_to(root).as_posix())
        for path in reversed(created_dirs):
            try:
                check_dir(path)
                path.rmdir()
            except FileNotFoundError:
                continue
            except (DbtError, OSError):
                leftovers.append(str(path))
        suffix = (" Rollback incomplete; inspect: " + ", ".join(leftovers) if leftovers
                  else " No scaffold files were left behind.")
        raise DbtError(f"Could not create the dbt project: {exc}.{suffix}") from exc
