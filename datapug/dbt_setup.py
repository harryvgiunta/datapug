"""Plan and publish empty dbt projects and the optional Pagila examples."""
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

import yaml

from datapug.dbt import DbtError, _linked, _relative
from datapug.dbt_profiles import postgres_profile_output
from datapug.pagila_sqlite import PAGILA_SQLITE_SHA256, PAGILA_SQLITE_SIZE, SQLITE_UV_ARGS


TARGETS = {
    "postgres": "PostgreSQL",
    "duckdb": "DuckDB · local Parquet",
    "d1": "Cloudflare D1 · SQLite SQL",
}
PAGILA_PROJECT = "pagila_analytics"
_PAGILA_DB = "pagila.sqlite3"
_IGNORED = "/target/\n/logs/\n/dbt_packages/\nprofiles.yml\nprofiles.yaml\n"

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
    directories: tuple[str, ...] = ()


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
        setup = f"""This project targets **remote Cloudflare D1** using SQLite SQL. You can
browse and edit the files in DataPug without a dbt adapter.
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
(`DBT_PG_SCHEMA`, default `dbt_{project}`) and a role that can create models in
that schema and read any sources you add.
"""
        else:
            setup += """
Add your Parquet sources under `models/` before referencing them in a model.
Use `dbt build` in one invocation: in-memory models do not persist across invocations.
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

Project setup writes local files. It does not run dbt or execute SQL.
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


def _project_files(project: str, target: str, *, example: bool = False) -> list[tuple[str, str]]:
    config = {"name": project, "version": "1.0.0", "config-version": 2, "profile": project,
              "model-paths": ["models"], "test-paths": ["tests"], "clean-targets": ["target", "dbt_packages"]}
    if example:
        config["models"] = {project: {"+materialized": "view"}}
    ignored = _IGNORED
    if target == "sqlite":
        ignored += f"/{_PAGILA_DB}*\n/.user.yml\n"
    files = [("dbt_project.yml", _yaml_text(config)), (".gitignore", ignored)]
    if target == "sqlite":
        files.extend([("profiles.yml", _profile(target, project)), ("README.md", _sqlite_readme())])
    else:
        if target != "d1":
            files.append(("profiles.yml.example", _profile(target, project)))
        files.append(("README.md", _verification(target, project)))
    return files


def plan_scaffold(folder: str, project: str, target: str) -> DbtScaffold:
    """An empty project needs neither a live connection nor a catalog."""
    if target not in TARGETS:
        raise DbtError("Choose a supported native target.")
    name = setup_name(project, "Project name")
    return DbtScaffold(setup_directory(folder), tuple(_project_files(name, target)), directories=("models", "tests"))


def plan_pagila_postgres(folder: str) -> DbtScaffold:
    return _plan_pagila(folder, "postgres")


def plan_pagila_sqlite(folder: str) -> DbtScaffold:
    return _plan_pagila(folder, "sqlite")


def _plan_pagila(folder: str, target: str) -> DbtScaffold:
    model, summary = "stg_film", f"{PAGILA_PROJECT}_row_count"
    schema = "main" if target == "sqlite" else "public"
    table = {"name": "records", "identifier": "film"}
    sources = {"version": 2, "sources": [{"name": "raw_input", "schema": schema,
                "quoting": {"schema": True, "identifier": True}, "tables": [table]}]}
    properties = {"version": 2, "models": [
        {"name": model, "description": "Starter staging model over the selected input."},
        {"name": summary, "description": "One row with the number of staged input rows.",
         "columns": [{"name": "row_count", "description": "Number of rows in the staging model."}]},
    ]}
    files = [
        *_project_files(PAGILA_PROJECT, target, example=True),
        ("models/sources.yml", _yaml_text(sources)),
        (f"models/{model}.sql", "select *\nfrom {{ source('raw_input', 'records') }}\n"),
        (f"models/{summary}.sql", f"select count(*) as row_count\nfrom {{{{ ref('{model}') }}}}\n"),
        ("models/properties.yml", _yaml_text(properties)),
        ("tests/valid_row_count.sql", (
            f"select count(*) as failing_count\nfrom {{{{ ref('{summary}') }}}}\n"
            "having count(*) <> 1 or count(row_count) <> 1 or min(row_count) < 0\n"
        )),
        ("tests/valid_input_key.sql", (
            'select staged."film_id" as failing_key\n'
            f"from {{{{ ref('{model}') }}}} as staged\n"
            'group by staged."film_id"\nhaving staged."film_id" is null or count(*) > 1\n'
        )),
    ]
    if target == "sqlite":
        license_text = Path(__file__).with_name("PAGILA-LICENSE.txt").read_text(encoding="utf-8")
        files.append(("PAGILA-LICENSE.txt", license_text))
        database = ScaffoldBinary(_PAGILA_DB, PAGILA_SQLITE_SIZE, PAGILA_SQLITE_SHA256)
        return DbtScaffold(setup_directory(folder), tuple(files), (database,))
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
        for name in plan.directories:
            directory = _relative(name)
            if len(directory.parts) != 1:
                raise DbtError("Choose a top-level project directory.")
            make_dir(root / directory)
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
