"""Import the pinned, standalone Pagila dbt project on explicit creation only."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from time import monotonic
from typing import Literal
from zipfile import ZipFile

import httpx
import yaml

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_setup import DbtScaffold, ScaffoldBinary, SetupDirectory, write_scaffold
from datapug_dbt.pagila_sqlite import PAGILA_SQLITE_SHA256, PAGILA_SQLITE_SIZE

PAGILA_PROJECT = "pagila_analytics"
PAGILA_REPOSITORY = "harryvgiunta/pagila-analytics"
_RELEASE_URL = f"https://github.com/{PAGILA_REPOSITORY}/releases/download/v1.0.1/pagila-analytics.zip"
_RELEASE_SIZE = 1_876_234
_RELEASE_SHA256 = "d1fd0e534f51470494ae1c31ab340e55934486ad1bee0c67041e6478481626d4"


def download_release() -> bytes:
    """Fetch the fixed release asset, bounding even responses without a Content-Length."""
    deadline = monotonic() + 30
    data = BytesIO()
    try:
        with httpx.stream("GET", _RELEASE_URL, follow_redirects=True, timeout=8,
                          headers={"Accept-Encoding": "identity"}) as response:
            response.raise_for_status()
            for chunk in response.iter_raw():
                if data.tell() + len(chunk) > _RELEASE_SIZE or monotonic() > deadline:
                    raise DbtError("Pagila download exceeded the expected size or time limit. No project was created.")
                data.write(chunk)
    except httpx.HTTPError:
        raise DbtError(f"Could not download {PAGILA_REPOSITORY} from GitHub. Check your connection or "
                       "open a local clone instead. No project was created.") from None
    return data.getvalue()


@dataclass(frozen=True)
class PagilaProject:
    plan: DbtScaffold
    inputs: dict[str, tuple[str, ...]]
    exercise: str
    database: bytes | None

    def write(self) -> None:
        sources = {self.plan.binaries[0].name: self.database} if self.database is not None else None
        write_scaffold(self.plan, binary_sources=sources)


def load_pagila(directory: SetupDirectory, target: Literal["sqlite", "postgres"]) -> PagilaProject:
    """Authenticate the entire archive before reading any paths, profile, prompt or SQL."""
    data = download_release()
    if len(data) != _RELEASE_SIZE:
        raise DbtError("Incomplete Pagila project download. No project was created.")
    if sha256(data).hexdigest() != _RELEASE_SHA256:
        raise DbtError("Pagila project failed SHA-256 verification. No project was created.")

    # Never extract directly into a user directory. Publish through the normal
    # exclusive scaffold writer, including its destination checks and rollback.
    with ZipFile(BytesIO(data)) as release:
        files = {item.filename: release.read(item).decode("utf-8") for item in release.infolist()
                 if not item.is_dir() and item.filename != "data/public.db"}
        database = release.read("data/public.db") if target == "sqlite" else None

    sources = yaml.safe_load(files["models/sources.yml"])
    source, = sources["sources"]
    inputs = {table["identifier"]: tuple(column["name"] for column in table["columns"])
              for table in source["tables"]}
    binaries = ()
    if target == "sqlite":
        # The wizard gives each user a writable, single-file database so the
        # catalog is available before dbt runs. A clone instead attaches public.db.
        source["schema"] = "main"
        files["models/sources.yml"] = yaml.safe_dump(sources, sort_keys=False)
        binaries = (ScaffoldBinary("pagila.sqlite3", PAGILA_SQLITE_SIZE, PAGILA_SQLITE_SHA256),)
    else:
        del files["profiles.yml"]  # PostgreSQL uses the user's private profiles directory.
    files[".gitignore"] += "\n/profiles.yml\n/data/public.db\n"
    return PagilaProject(DbtScaffold(directory, tuple(files.items()), binaries), inputs,
                         files["EXERCISE.md"].strip(), database)
