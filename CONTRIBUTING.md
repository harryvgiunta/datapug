# Contributing to DataPug

DataPug is a free, MIT-licensed terminal SQL workspace in early alpha, built with substantial AI help. Bug reports and documentation fixes are as welcome as code.

## Useful places to start

- Report friction in keyboard navigation, installation, terminal layouts, or results handling.
- Share a small query that exposes a completion or editing problem. Include the caret position.
- For a guide, lead with the task, show what to select, and say what the reader should see. Use one worked example for a difficult idea, as in the [lineage guide](docs/lineage.md). Preserve old bookmarks when moving instructions.

Check [open issues](https://github.com/harryvgiunta/datapug/issues) before starting. Discuss large changes there first. The supported sources are PostgreSQL, local Parquet through DuckDB, and Cloudflare D1. Don't add a generic adapter, a local SQLite-file source, or the old query DSL.

## Reporting a bug

Include what you expected, what happened, and the fewest steps that reproduce it. List your OS, terminal or multiplexer, Python version, DataPug commit, and relevant source type and database version.

Use synthetic SQL or a redacted screenshot. Never share passwords, tokens, keys, private rows, or your app state directory. Drafts, history, and chats can contain secrets even when credential fields are masked.

## Local setup

Install Python 3.13+ and [uv](https://docs.astral.sh/uv/). From the checkout, run:

```sh
uv sync --locked
uv run datapug
```

## Branch workflow

Use `dev` as the integration branch. Commit, merge topic branches, and push to `dev` after running the targeted tests for the change. Do not run the full suite for routine development pushes.

On a `dev` push, CI compares the before and after commits and runs the affected test modules selected by `.github/select_tests.py`. Changes to multiple areas select their combined tests; documentation alone does not run pytest.

`main` is protected. Open a `dev` to `main` pull request only when the maintainer explicitly asks. The PR runs the full suite before merge, including PostgreSQL and Windows checks. Merging does not run the same suite again. Release tags retain their own verification before publication.

Use a restricted role in an isolated database; manual SQL can change data and schema.

## Verification

Run the checks that exercise your change. Include the commands and results in your pull request. For a documentation-only change, follow the links and read the rendered page on GitHub.

| Change | Check |
| --- | --- |
| SQL, editor, or workspace behavior | Run the relevant test file with `uv run --locked pytest -q`. UI tests use Textual `App.run_test()` and Pilot. |
| IntelliSense | `uv run --locked pytest -q -m intellisense` covers suggestions, keystrokes, edits, and undo. |
| PostgreSQL behavior | Set `DATAPUG_TEST_POSTGRES_DSN` to an **isolated test database**, then run `uv run --locked pytest -q -m postgres`. With no DSN these checks skip. |
| Package | `uv build`. Install the wheel with `uv tool install --python 3.13 <wheel-path>` and launch outside the checkout with an empty `DATAPUG_DATA_DIR`. |

### Editor latency

```sh
uv run --locked python -m benchmarks.completion --authoring --samples 2 --size 16 --model-lines 24 --history 100
```

The benchmark reports time to the visible suggestion or diagnostic, plus wrong suggestions, false underlines, and missed results. Report parameters with results; two samples are a smoke check, not a performance baseline.

### What CI checks

- **Default suite:** 20 GitHub Actions workers split pytest cases by node ID. To reproduce worker 7 locally, set `DATAPUG_TEST_SHARD=7/20` and run `uv run --locked pytest -q`. Leave it unset to run normally. CI reports the ten slowest timings per worker; account concurrency limits may queue workers.
- **PostgreSQL:** CI builds the pinned 18.7 server and checks `server_version_num = 180007` before running PostgreSQL tests. **Windows** also checks case-insensitive paths, junctions, and workspace locking.
- **SQLite example:** Pagila integration tests fetch the [pinned project ZIP](https://github.com/harryvgiunta/pagila-analytics/releases/download/v1.0.0/pagila-analytics.zip) once per test session. To work offline set `DATAPUG_TEST_PAGILA_ARCHIVE` to that ZIP on disk. After using the SQLite adapter once, set `DATAPUG_TEST_SQLITE_DBT=1` and run `uv run --locked pytest -q tests/test_pagila_sqlite_project.py tests/test_pagila_sqlite_menu.py` to exercise the full build and editor.
- **AI transport types:** To run the same type check as CI:

  ```sh
  uv run --locked pyright datapug/ai/client.py datapug/ai/dbt_setup.py datapug/ai/page_details.py datapug/ai/sql_completion.py tests/test_ai_client.py
  ```

### Publishing a release

A `vX.Y.Z` tag must match `pyproject.toml`. The release job tests the tagged commit, installs the wheel outside the checkout, checks `--version` and `--help`, and opens setup without connecting. It verifies the tag still points at the tested commit before publishing the wheel, source archive, and `SHA256SUMS` to GitHub Releases, not PyPI.

## Pull requests

- Explain the user-visible problem and how you verified the fix. Keep tests deterministic and focused on behavior. For visible UI changes, attach a redacted screenshot or short recording.
- Preserve native SQL, source isolation, keyboard behavior, credential safety, cancellation, and explicit AI acceptance. Local completion must stay offline while typing.
- Use the existing `pyproject.toml` and `uv.lock`. The distribution, Python package, and CLI are all `datapug`.
- Update the relevant guide when behavior changes. Review AI-assisted contributions yourself. Preserve the original MIT copyright and license notices.
