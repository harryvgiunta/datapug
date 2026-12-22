# DataPug

![Luna, the SQL-text pug from the DataPug opening screen](assets/intro-pug.svg)

DataPug is a keyboard-first terminal workspace for dbt and native SQL. [Connect a data source](docs/install.md#connect-a-source) or [open an existing dbt project](docs/dbt-projects.md#open-an-existing-project).

## Install

Install [uv](https://docs.astral.sh/uv/), then choose either the lightweight core SQL IDE or add the official **`datapug-dbt`** extension:

```sh
# Lightweight core SQL IDE (PostgreSQL, Cloudflare D1, Parquet, Git, AI — no dbt bundle)
uv tool install --python 3.13 git+https://github.com/harryvgiunta/datapug.git

# Core IDE + official datapug-dbt extension (Explorer, Jinja, Runs, Lineage, YAML sheet, dbt AI skills)
uv tool install --python 3.13 git+https://github.com/harryvgiunta/datapug.git \
  --with "git+https://github.com/harryvgiunta/datapug.git#subdirectory=packages/datapug-dbt"
```

`datapug-dbt` uses your project's existing `dbt` or `uv run dbt` runtime by default. To also bundle `dbt-core` and `dbt-postgres`, install the `[postgres]` extra on `datapug-dbt`. Set `DATAPUG_DISABLE_EXTENSIONS=1` to launch core-only without uninstalling extensions.

From a dbt project directory, run `datapug .` to open it. To start without a project, run `datapug` without the dot. To start from a template, [create a Pagila dbt project](https://github.com/harryvgiunta/pagila-analytics/generate), clone your copy and run `datapug .` inside it.

DataPug checks for [updates](docs/install.md#upgrade-datapug) on startup. To install one now, close DataPug and run `datapug upgrade`. You can also enable automatic updates in **Settings → General**.

## Local SQLite

**Standalone files (planned):** The goal is to open an existing `.db`, `.sqlite` or `.sqlite3` file from **Add data source** (`Ctrl+O`), browse its schema and run SQL with SQLite IntelliSense. This option isn't available yet. [Cloudflare D1](docs/sql.md#cloudflare-d1) connects to a remote database, not a file on your machine.

**Existing SQLite dbt project:** Run `datapug .` in the folder containing `dbt_project.yml`. Check the [SQLite target in Project Home](docs/dbt-projects.md#choose-the-dbt-profile-target-and-runtime), browse **Schema**, then press **Ctrl+N** for a query and **Ctrl+Enter** to preview up to 100 rows.

**Try SQLite without an account:** Run `datapug --setup` and choose **Try DataPug** to [download the local SQLite example](docs/examples.md#sqlite-dbt-example). The first query may use `uv` to download Python and `dbt-sqlite`.

## What do you want to do?

| Task | Start here |
| --- | --- |
| Moving from dbt Cloud IDE? | [Coming from dbt Cloud](docs/dbt-cloud-quickstart.md): habit mapping and first 5 minutes on PostgreSQL. |
| See where a model or column gets its data | [Trace lineage, step by step](docs/lineage.md) |
| Check what depends on a model before editing it | [Review the impact of a change](docs/lineage.md#review-the-impact-of-a-change) |
| Find where a failing key was lost or duplicated | [Investigate a failed test](docs/investigate-tests.md) · [Watch the walkthrough](assets/investigate-order-grain.gif) |
| Run SQL | [Run a query](docs/sql.md#run-a-query): **Ctrl+Enter** runs the selection or script. **Ctrl+Shift+Enter** invokes the selected toolbar action. Use `\run-statement` for only the statement at the caret. |
| Find a shortcut or use a small terminal | [Workspace and keys](docs/workspace.md) |

For installation, dbt editing, AI, and settings, see the [user guide](GUIDE.md).

## Migrate from PGTUI

Close both apps and leave `~/.pgtui` in place. Run `datapug --migrate-from-pgtui` to preview without changing anything. The [migration guide](docs/migration.md) explains how to import connections, dbt settings, and AI providers, and what stays in PGTUI.

[Report a bug or contribute](CONTRIBUTING.md) · [MIT license](LICENSE)
