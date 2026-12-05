"""Locate the public Pagila fixture or fetch its immutable Git blob on explicit creation."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import httpx

from datapug.dbt import DbtError

PAGILA_SQLITE_SIZE = 5_771_264
PAGILA_SQLITE_SHA256 = "aa1d16617a4313b50d28ee0eaa1b00e94b3dd8181195ace6d86da2e101d13e60"
SQLITE_UV_RUNTIME = "uv:dbt-sqlite"
SQLITE_UV_ARGS = ("--no-config", "tool", "run", "--python", "3.12", "--from", "dbt-core==1.10.15",
                  "--with", "dbt-sqlite==1.10.0", "dbt")
_REPLICA = Path("examples/pagila-sqlite/pagila.sqlite3")
_BLOB_URL = ("https://api.github.com/repos/harryvgiunta/datapug/git/blobs/"
             "7614a0eadb747b8a0bf5df98f8bf4bdf5904761e")


def checkout_replica() -> Path | None:
    path = Path(__file__).resolve().parents[1] / _REPLICA
    return path if path.is_file() else None


@contextmanager
def replica_source(checkout: Path | None) -> Iterator[Path]:
    """Use the reviewed origin. The scaffold writer verifies the staged copy before publishing."""
    if checkout is not None:
        yield checkout
        return
    with TemporaryDirectory(prefix="datapug-pagila-") as directory:
        path = Path(directory) / _REPLICA.name
        headers = {"Accept": "application/vnd.github.raw+json", "Accept-Encoding": "identity"}
        deadline = monotonic() + 30
        try:
            with httpx.stream("GET", _BLOB_URL, headers=headers, timeout=8) as response, path.open("xb") as out:
                response.raise_for_status()
                size = 0
                for chunk in response.iter_raw():
                    size += len(chunk)
                    if size > PAGILA_SQLITE_SIZE or monotonic() > deadline:
                        raise DbtError("Pagila download exceeded the expected size or time limit. No project was created.")
                    out.write(chunk)
                if size != PAGILA_SQLITE_SIZE:
                    raise DbtError("Incomplete Pagila database download. No project was created.")
        except httpx.HTTPError:
            raise DbtError("Could not download Pagila from GitHub. Check your connection or use a DataPug checkout "
                           "containing examples/pagila-sqlite/pagila.sqlite3.") from None
        yield path
