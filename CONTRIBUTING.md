# Contributing to DataPug

DataPug is an early-alpha terminal SQL workspace, built with substantial AI help.
It is free, MIT-licensed, and will stay free. Users, bug reports, documentation fixes,
and focused code contributions are welcome. You do not need to contribute code to help.

## Useful places to start

- Try your normal PostgreSQL, local Parquet, or Cloudflare D1 workflow and report
  where typing, completion, navigation, forms, or results handling gets in the way.
- Improve SQL completion against real query shapes: aliases, joins, CTEs, grouping,
  quoted identifiers, and incomplete SQL.
- Improve keyboard accessibility, terminal layouts, installation instructions,
  and understandable, credential-safe error hints.
- Add a regression for a real user-visible bug that existing tests do not cover.

Check [open issues](https://github.com/harryvgiunta/datapug/issues) before starting.
For a large change or a new backend, open an issue to discuss it first. The current
scope is deliberately PostgreSQL, local Parquet through DuckDB, and Cloudflare D1.
Do not restore the old query DSL, generic database adapters, or a local SQLite-file source.

## Reporting a bug

Include:

1. What you expected and what happened.
2. Your OS, terminal/multiplexer, Python version, and DataPug commit.
3. Source type and database version, if relevant.
4. The smallest reproducible steps, including caret position for completion bugs.
5. Synthetic SQL/schema or a redacted screenshot when useful.

Never attach connection passwords, D1 tokens, AI API keys, connection strings with
secrets, private query results, or your entire DataPug state directory. SQL, page drafts,
history, and chats can contain sensitive information even when credentials are masked.
Use a restricted database role: manual SQL can modify data and schema.

## Local setup

Install Python 3.13+ and [uv](https://docs.astral.sh/uv/). From the checkout, run:

```sh
uv sync --locked
uv run datapug
```

For a pull request, fork the repository on GitHub and push a branch to your fork.
The commands above also work for trying the application without contributing code.

## Verification

Run the smallest relevant tests while working, then include the commands and results
in your pull request:

```sh
uv run --locked pytest -q
uv build
```

To verify installation outside the source tree, install the wheel in `dist/`
with `uv tool install --python 3.13 <wheel-path>` and launch it from another
directory with an empty `DATAPUG_DATA_DIR`. For a `vX.Y.Z` release, the tag must
match `pyproject.toml`. CI runs on the tagged commit, including the pinned
PostgreSQL job. Release checks the tested SHA, installs the wheel outside the
checkout, checks `--version` and `--help`, and opens and skips the setup guide
without connecting. It rechecks the remote tag before publishing the wheel,
source archive and `SHA256SUMS` to GitHub Releases. It does not publish to PyPI.

For IntelliSense changes, run `uv run --locked pytest -q -m intellisense`.
This covers native scopes and ranking, dbt argument and suffix edits, and actual
keystrokes in the Textual editor. The typing traces accept visible items with
the configured accept key and check the resulting SQL, caret, next popup, and undo behavior.
The default CI suite collects these same tests. Optional live PostgreSQL cases
use `DATAPUG_TEST_POSTGRES_DSN`; the dbt typing traces need no credentials.

For an editor latency change, use a small synthetic key-to-render benchmark:

```sh
uv run --locked python -m benchmarks.completion --authoring --samples 2 --size 16 --model-lines 24 --history 100
```

It reports p50/p95 for the expected visible completion and the dbt diagnostic,
alongside wrong first suggestions, false underlines and missed results. It uses
generated SQL and a linked dbt project, warm and cold catalogs, and an occupied
source. Report the parameters with the measurements; debounce settings are not
measured latency, and two samples are a quick check, not a performance baseline.

On pushes and pull requests, CI uses Python 3.13 and `uv sync --locked`.
It gates the default suite, including Textual Pilot, temporary Parquet, and the
D1 HTTP adapter against a test-only Cloudflare-protocol harness backed by
temporary SQLite. The default job requires no real database, Cloudflare, or AI
credentials.

CI also gates the AI stream contract with the locked Pyright checker:

```sh
uv run --locked pyright datapug/ai/client.py datapug/ai/dbt_setup.py datapug/ai/page_details.py datapug/ai/sql_completion.py tests/test_ai_client.py
```

This checks the transport, dbt setup, page details, inline SQL completion, and
transport tests. The Textual chat uses the same stream and is covered by UI
tests; the chat module is not part of the CLI type gate. Editor Pyright
diagnostics remain enabled for the whole workspace.

The separate PostgreSQL job starts the isolated Compose service, which builds
the checksummed PostgreSQL 18.7 source using `postgres.Dockerfile` rather than
depending on a published `postgres:18.7` tag. CI checks that the running server
reports `server_version_num = 180007` before testing. To run the same selection
locally, set `DATAPUG_TEST_POSTGRES_DSN` to your own **isolated test database**:

```sh
uv run --locked pytest -q -m postgres
```

Live PostgreSQL checks skip when the DSN is unset. Never use production data or
someone else's credentials for live database or AI-provider checks.
The Windows job covers case-insensitive move paths, junctions, and workspace locking.

UI changes should exercise the actual Textual surface through `App.run_test()`/Pilot.
Keep regression tests deterministic and focused on behavior, not implementation text.

## Pull requests

- Keep changes focused and explain the user-visible problem and solution.
- Preserve native SQL, source isolation, keyboard behavior, credential safety,
  cancellation, and explicit AI acceptance. Local completion must not query a
  database or provider on each keystroke.
- Use the existing `pyproject.toml`/`uv.lock` dependency setup and repository patterns.
- Update relevant documentation when behavior changes. Include a screenshot or
  short recording for visible UI changes, with all private information removed.
- AI-assisted contributions are welcome. Review what you submit, understand the
  behavior, and report what you actually verified; generated code is not proof.
- Preserve the original MIT copyright and license notices.

The distribution, Python package, and installed command are all named `datapug`.
