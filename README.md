# DataPug

![Luna, the SQL-text pug from the DataPug opening screen](assets/intro-pug.svg)

DataPug is a keyboard-first terminal workspace for dbt and native SQL. Work with PostgreSQL, Cloudflare D1, or a local Parquet file.

## Open a project

Install [uv](https://docs.astral.sh/uv/), then run these commands from your dbt project directory:

```sh
uv tool install --python 3.13 git+https://github.com/harryvgiunta/datapug.git
datapug .
```

No project yet? [Use the standalone Pagila dbt template](https://github.com/harryvgiunta/pagila-analytics/generate), clone your copy and run `datapug .` inside it. Or run `datapug --setup` and choose **Choose example project → sqlite (no docker required)** to [download a local copy](docs/examples.md#sqlite-dbt-example). No database credentials needed. To open DataPug without a project, run `datapug` without the dot.

DataPug checks for [updates](docs/install.md#upgrade-datapug) on startup. To install one now, close DataPug and run `datapug upgrade`. You can also enable automatic updates in **Settings → General**.

## What do you want to do?

| Task | Start here |
| --- | --- |
| Moving from dbt Cloud IDE? | [Coming from dbt Cloud](docs/dbt-cloud-quickstart.md): habit mapping and first 5 minutes on PostgreSQL. |
| See where a model or column gets its data | [Trace lineage, step by step](docs/lineage.md) |
| Check what depends on a model before editing it | [Review the impact of a change](docs/lineage.md#review-the-impact-of-a-change) |
| Find where a failing key was lost or duplicated | [Investigate a failed test](docs/investigate-tests.md) · [Watch the walkthrough](assets/investigate-order-grain.gif) |
| Run SQL | [Run a query](docs/sql.md#run-a-query): **Ctrl+Shift+Enter** runs the statement at the caret; **Ctrl+Enter** runs the selection or script. |
| Find a shortcut or use a small terminal | [Workspace and keys](docs/workspace.md) |

For installation, dbt editing, AI, and settings, see the [user guide](GUIDE.md).

## Migrate from PGTUI

Close both apps and leave `~/.pgtui` in place. Run `datapug --migrate-from-pgtui` to preview without changing anything. The [migration guide](docs/migration.md) explains how to import connections, dbt settings, and AI providers, and what stays in PGTUI.

[Report a bug or contribute](CONTRIBUTING.md) · [MIT license](LICENSE)
