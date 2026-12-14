# DataPug User Guide

New to DataPug? [Install it](docs/install.md) and [open setup](#first-run-setup). To explore dbt without a server, [start the Pagila example](docs/examples.md#sqlite-dbt-example).

## Lineage and editor feedback

- [Trace a model or column](docs/lineage.md): find what feeds it and what uses it. Follow the example in **dbt → Lineage**.
- [Review the impact of a change](docs/lineage.md#review-the-impact-of-a-change): compare a draft with a saved manifest before deciding what to test.
- <a name="investigate-a-failed-data-test"></a>[Investigate a failed data test](docs/investigate-tests.md): follow one failing key to the step where it was lost or duplicated.
- [Inspect a field or jump to a warning](docs/dbt-editor.md): get feedback while editing without running dbt.

## Work on a dbt project

- [Coming from dbt Cloud](docs/dbt-cloud-quickstart.md): quick habit mapping and first 5 minutes on PostgreSQL.
- <a name="dbt-workspace"></a><a name="open-and-edit-an-existing-project"></a><a name="create-a-project-with-the-setup-assistant"></a>[Open or create a project](docs/dbt-projects.md) and choose its profile, target, and runtime, or [run terminal commands and project tasks](docs/dbt-projects.md#run-terminal-commands-and-project-tasks).
- <a name="explorer-actions"></a><a name="rename-a-model-or-output-column"></a>[Edit files, search & replace, manage exposures, and sync with Git](docs/dbt-files.md), or [check files with your team's SQL tools](docs/dbt-projects.md#run-project-sql-tools).
- <a name="sql--dbt-switch"></a><a name="compile-and-preview-with-dbt"></a>[Switch between SQL and dbt](docs/dbt-runs.md#switch-between-sql-and-dbt) or [compile and preview one model](docs/dbt-runs.md#compile-and-preview-a-model).
- <a name="run-a-model-with-dbt"></a><a name="project-variables-and-per-run-overrides"></a>[Run a model, build, or test](docs/dbt-runs.md#run-a-model-with-dbt) or [set variables for one run](docs/dbt-runs.md#set-project-variables-or-override-one-run).
- [Build or update several models with one AI request](docs/ai.md#ask-about-a-page-dbt-project-or-local-function), review their SQL/YAML together, then authorize scoped dbt verification.

## Write and run SQL

- <a name="native-sql"></a>[Run SQL and work with results](docs/sql.md): run the statement at the caret, page through rows, or export a result.
- <a name="postgresql-schema-catalog"></a><a name="cloudflare-d1"></a>[Browse the PostgreSQL schema](docs/sql.md#postgresql-schema-catalog) or [check what D1 supports](docs/sql.md#cloudflare-d1).
- <a name="intellisense"></a><a name="ai-completion"></a>[Get local SQL suggestions](docs/completion.md) or [request an inline AI suggestion](docs/completion.md#ai-completion).
- <a name="saved-sql-functions"></a><a name="data-quality-library"></a>[Save a reusable SQL function](docs/functions.md) or [run a data-quality check](docs/functions.md#data-quality-library).

## Manage your workspace

- <a name="workspace-and-keys"></a>[Pages, results, and keyboard shortcuts](docs/workspace.md)
- <a name="ai-assistance-and-privacy"></a><a name="assistant-skills"></a>[AI permissions](docs/ai.md#choose-what-chat-may-share-and-check) and [dbt editing with AI](docs/ai.md#bundled-assistant-skills)
- <a name="workspace-insights-local-run-receipts"></a><a name="local-state"></a>[Local run receipts](docs/workspace.md#local-run-receipts) and [what DataPug saves](docs/workspace.md#local-state)
- <a name="import-connections-from-pgtui"></a>[Import connections and settings from PGTUI](docs/migration.md)

## Install and connect

- <a name="run"></a>[Install or run from a checkout](docs/install.md), [connect a source](docs/install.md#connect-a-source), or [use headless Linux without a keyring](docs/install.md#headless-linux-or-a-locked-keyring).
- <a name="sqlite-dbt-example"></a>[Try the SQLite dbt example](docs/examples.md#sqlite-dbt-example) without Docker or credentials.
- <a name="postgresql-release-and-local-service"></a><a name="optional-pagila-test-data"></a>[Start a local PostgreSQL server](docs/examples.md#start-the-local-postgresql-service) and optionally [load Pagila](docs/examples.md#optional-pagila-test-data).

## First-run setup

Run `datapug` without a directory in an interactive terminal. On first launch, use **Tab** or the arrows to move and **Enter** to choose:

- **Try DataPug** opens the [local SQLite example](docs/examples.md#sqlite-dbt-example). Choose an empty or new folder, then **Create** to download Pagila. No Docker, login, AI provider or build is required. In the blank query, type `select count(*) as films from main.film` and press **Ctrl+Enter** to see 1,000 films. The first query needs `uv` on `PATH` and may download the SQLite adapter and Python.
- **Open a dbt project…** opens a local checkout or subdirectory just like `datapug .`, without connecting to a database.
- [Connect PostgreSQL, Cloudflare D1 or open local Parquet](docs/install.md#connect-a-source) to start working directly with your own data. **Esc** starts offline.

Choose **Setup guide** for the full six steps below. Use **Space** for a checkbox. To try the sample later, run `datapug --setup` and press **Enter** on **Try DataPug**. The next screen asks before downloading. **Open a dbt project…** is also available directly on step one. Both shortcuts exit the guide on success.

1. **Source:** Choose **Use existing data source** to continue setup in a workspace you already added. An open connection is reused; for a disconnected source, confirm **Connect** in the prefilled form. You can also stay offline, add a [new source](docs/install.md#connect-a-source), or [choose an example project](docs/examples.md).
2. **Workspace:** Name the active query page without changing its SQL or any dbt
   file. Set the results page size, visible panes, and theme across the application.
   New installations use **DataPug Dark**, the palette from the website workbench.
   To apply it to an existing installation, open **Settings → Theme → DataPug Dark**.
   A previously saved theme stays selected. For the same typeface, choose
   [Geist Mono](https://github.com/vercel/geist-font/releases) in your terminal emulator’s font settings.
   Pages, drafts, history, and the selected dbt target belong to the source. Workspaces can [share one dbt project's settings](docs/dbt-projects.md#choose-the-dbt-profile-target-and-runtime).
3. **dbt:** Leave it off, link a folder containing `dbt_project.yml`, or [create an empty project](docs/dbt-projects.md#create-an-empty-project). A connection is optional.
4. **Controls:** Practice shortcuts or open the full key list.
5. **AI and privacy:** Skip this step or choose a provider. Opening the step does not contact a provider or grant it permission to read data.
6. **Review:** Check your choices and finish. Setup itself never runs SQL or dbt.

**Next** leaves a setting as it is. **Esc** skips to the workspace; **Ctrl+Q** exits without marking setup complete. Neither undoes choices you've already saved.

### Returning to the workspace

`datapug .` opens the project directly. On other interactive launches, type to enter the editor or press **Esc** to skip the opening screen. To disable it, use **Settings → General → Entry screen**.

To replay setup, run `datapug --setup` (from the checkout: `uv run --locked datapug --setup`) or choose **Settings → General → Setup guide**. This skips automatic connection for that launch without resetting settings. Use it on its own, not with a project path or migration.

<a name="development"></a><a name="license"></a>[Contribute or report a problem](CONTRIBUTING.md) · [MIT license](LICENSE)
