# PugTUI

![Luna, the SQL-text pug from the PugTUI opening screen](assets/intro-pug.svg)

A keyboard-first terminal workspace for dbt and PostgreSQL. Build a model, trace a failed test to the rows that caused it, and check the fix. Also supports Cloudflare D1 and local Parquet.

Install with [uv](https://docs.astral.sh/uv/), then open your dbt project:

```sh
uv tool install --python 3.13 git+https://github.com/harryvgiunta/pugtui.git
pugtui .
```

For a SQL session without dbt, run `pugtui`. Use a development target or restricted database role.

[User guide](GUIDE.md) · [Migrate from PGTUI](#migrate-from-pgtui) · [Watch an investigation](assets/investigate-order-grain.gif) · [Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)

## Migrate from PGTUI

Close both apps and use the same OS account on the original machine. Leave the old
`~/.pgtui` directory in place: its absolute path is used to find saved credentials.
Preview the import first. This does not change any files or open the keyring:

```sh
pugtui --migrate-from-pgtui
```

To import the missing records, unlock your OS keyring and run:

```sh
pugtui --migrate-from-pgtui --apply
```

- **Connections:** Imports PostgreSQL and Cloudflare D1 connections and local Parquet bookmarks. Remembered passwords and tokens are copied into new OS keyring entries. Re-enter session-only or missing credentials the next time you connect.
- **dbt:** Imports each workspace's project home, enabled state, profiles path, target and runtime overrides, default sources YAML path, and model preferences. Project-only bookmarks, PostgreSQL links and protected dbt targets are included. You can rerun the migration after importing connections; an already configured PugTUI workspace keeps its dbt settings.
- **AI providers:** Imports profiles, remembered keys and custom headers. Providers with a missing saved secret are skipped. Add `--connections-only` to both commands to skip both dbt and AI settings.
- **What stays put:** The old files and keyring entries are untouched. Drafts, history, functions and chats are not imported. Project files and `profiles.yml` are neither opened nor copied. No SQL or dbt commands run, and the active workspace does not change.

For a custom old data directory, pass its original path after `--migrate-from-pgtui`
or set `PGTUI_DATA_DIR`. The destination defaults to `~/.pugtui`; override it with
`PUGTUI_DATA_DIR`. See the [migration guide](GUIDE.md#import-connections-from-pgtui) for recovery details.
