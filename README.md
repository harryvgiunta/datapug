# DataPug

![Luna, the SQL-text pug from the DataPug opening screen](assets/intro-pug.svg)

A keyboard-first terminal workspace for dbt and PostgreSQL. Build a model, trace a failed test to the rows that caused it, and check the fix. Also supports Cloudflare D1 and local Parquet.

Install with [uv](https://docs.astral.sh/uv/), then open your dbt project:

```sh
uv tool install --python 3.13 git+https://github.com/harryvgiunta/datapug.git
datapug .
```

Run `datapug` without a directory for the [first-run setup guide](GUIDE.md#first-run-setup). To launch the guide on demand, including after migration, run **`datapug --setup`** (from this checkout: `uv run --locked datapug --setup`). You can also reopen it from **Settings → General → Setup guide**. Skip any step, or use a development target or restricted database role when connecting.

To try dbt without Docker, choose **Choose example project → sqlite (no docker required)** in setup. **Create** opens a writable copy of the full [Pagila SQLite database](examples/pagila-sqlite/pagila.sqlite3) in its own project workspace. Skip optional AI setup or save an OpenAI-compatible provider, then [build the example](GUIDE.md#sqlite-dbt-example) to run the same models and tests as the PostgreSQL sample.

[User guide](GUIDE.md) · [Migrate from PGTUI](#migrate-from-pgtui) · [Watch an investigation](assets/investigate-order-grain.gif) · [Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)

In the editor, **Ctrl+Shift+Enter** runs just the native statement at the caret;
**Ctrl+Enter** runs the selection or script. For dbt, see [project tools and model
impact](GUIDE.md#explorer-actions) or [investigate a failed test](GUIDE.md#investigate-a-failed-data-test).
For small terminals, see [workspace and keys](GUIDE.md#workspace-and-keys).

## Migrate from PGTUI

Close both apps and use the same OS account on the original machine. Leave the old
`~/.pgtui` directory in place: its absolute path is used to find saved credentials.
Preview the import first. This does not change any files or open the keyring:

```sh
datapug --migrate-from-pgtui
```

To import the missing records, unlock your OS keyring and run:

```sh
datapug --migrate-from-pgtui --apply
```

- **Connections:** Imports PostgreSQL and Cloudflare D1 connections and local Parquet bookmarks. Remembered passwords and tokens are copied into new OS keyring entries. Re-enter session-only or missing credentials the next time you connect.
- **dbt:** Imports each workspace's project home, enabled state, profiles path, target and runtime overrides, default sources YAML path, and model preferences. Project-only bookmarks, PostgreSQL links and protected dbt targets are included. You can rerun the migration after importing connections; an already configured DataPug workspace keeps its dbt settings.
- **AI providers:** Imports profiles, remembered keys and custom headers. Providers with a missing saved secret are skipped. Add `--connections-only` to both commands to skip both dbt and AI settings.
- **What stays put:** The old files and keyring entries are untouched. Drafts, history, functions and chats are not imported. Project files and `profiles.yml` are neither opened nor copied. No SQL or dbt commands run, and the active workspace does not change.

For a custom old data directory, pass its original path after `--migrate-from-pgtui`
or set `PGTUI_DATA_DIR`. The destination defaults to `~/.datapug`; override it with
`DATAPUG_DATA_DIR`. See the [migration guide](GUIDE.md#import-connections-from-pgtui) for recovery details.
