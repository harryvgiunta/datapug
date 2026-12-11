# Open and configure a dbt project

Open a checkout or create a starter project, choose where dbt runs, and review project-wide changes before applying them.

[User guide](../GUIDE.md)

## Open an existing project

1. From the project directory or any subdirectory, run `datapug .`. If you run DataPug from its own source checkout, use `uv run datapug <project-directory>` instead.
2. DataPug finds the nearest `dbt_project.yml`, opens **dbt → Files**, and restores that project's workspace and drafts. It does not connect a native SQL source or run dbt at startup.
3. [Open a model](dbt-files.md#open-or-create-a-model) to start editing. A native connection is optional. SQLite projects preview queries and models on their dbt target. For PostgreSQL, choose **Source → Link / open PostgreSQL…** to open a saved development connection. Its workspace restores its own drafts; the project-only draft stays where it was. Neither runs.

**Starting in a data-source workspace instead?** In **Settings → Workspace Settings**, turn on **Enable dbt**. Choose **Open & Save Project Home**, enter the directory containing `dbt_project.yml`, and save. **Project Home** in the dbt explorer reopens these settings. Turning dbt off hides its tools and stops project-file autosave without removing drafts from **Pages**.

## Create a starter project

1. Choose **Settings → Workspace Settings → New dbt Project with AI**. You don't need to enable dbt first. Pick PostgreSQL, DuckDB for local Parquet, or remote Cloudflare D1 for SQLite SQL.
2. Enter a project name and an empty directory, or a new directory under an existing parent. Pick an existing data source for the target, or choose **Add a new data source**. If the source is disconnected, choose **Connect selected source** and confirm its prefilled connection form. Then select the upstream table, view, or Parquet input. **Remember** stores credentials in your OS keyring.
3. Choose what the models should prioritize and whether the input should always have rows. The configured AI provider receives only those two choices and the target type, not names, paths, connection details, or data. Accept its suggestions for views, tables, and starter tests, or choose your own settings without AI.
4. Choose **Create** to write starter models, tests, and setup guidance, link the workspace, and open the project's `README.md`. This does not overwrite files or run dbt.

PostgreSQL and DuckDB projects include a credential-free profile template and instructions for running `dbt debug`, `dbt parse`, and `dbt build` externally. D1 projects include verification instructions but no profile. You need an adapter that explicitly supports **remote Cloudflare D1**; local SQLite and `dbt-sqlite` are not substitutes.

Provider setup at the end is optional. Choose a saved provider or **Custom endpoint** for your own OpenAI-compatible URL and model. For **yolo-auto**, use its [signup](https://yolo-auto.com/signup), [plans](https://yolo-auto.com/pricing), or [sign-in and billing dashboard](https://yolo-auto.com/app); billing happens on the provider site. Back in DataPug, choose **Enter API key**, then **Save & use**. **Skip to workspace** or **Esc** keeps your current settings.

## Choose the dbt profile, target, and runtime

Open **dbt → Project Home**. These settings apply to dbt, not to **Run SQL** on the native connection.

| Setting | What to choose |
| --- | --- |
| **Path to dbt Profiles** | A private `profiles.yml` or its directory. If blank, DataPug looks in `DBT_PROFILES_DIR`, the project directory, then `~/.dbt`. |
| **Workspace Default Target Override** | Leave blank for the `target:` in the profile named by `dbt_project.yml`. If the default is templated, select a literal output. **Check Setup** shows the resolved `profiles.yml` path, available outputs, and whether the dbt PostgreSQL route matches your native connection (including any unset `env_var()` names). **Run dbt debug…** tests the profile and runtime through a guarded confirmation dialog. |
| **dbt Runtime Override** | A dbt executable or the directory of a Python environment containing dbt. Use an absolute or project-relative path. An invalid override is an error; DataPug does not silently use another runtime. |

With no runtime override, DataPug tries the project's `.venv` or `venv`, the active virtualenv or Conda environment, `PATH`, then bundled dbt Core. The SQLite example selects `uv:dbt-sqlite` for its isolated adapter; you can specify your own dbt-sqlite environment instead.

Set credentials and routing variables **before starting DataPug**, or use your private `profiles.yml`. Reviewed dbt commands inherit DataPug's process environment; they do not source activation scripts or load `.env` files from the project or a parent directory. For PostgreSQL targets, native failure investigation and materialization comparison verify literal or standalone non-secret `env_var()` routing fields without evaluating arbitrary Jinja or reading passwords.

## Run terminal commands and project tasks

Use **Terminal command…** (`\run-command`) to stay in one terminal without losing workspace state:

- **Non-interactive (stream in Runs):** runs a command with sanitized streamed output and cancellation in the **Runs** panel.
- **Interactive (suspend TUI):** suspends DataPug, hands the active terminal session to a command or interactive shell, then resumes and automatically reconciles modified files, Git state, and dbt metadata while preserving dirty drafts.

Before launch, the dialog displays the active dbt runtime, target, and profiles directory. Commands inherit the resolved dbt runtime environment (`PATH`, `VIRTUAL_ENV`, `DBT_PROFILES_DIR`, `DBT_TARGET`), and bare `dbt` invocations route to the active dbt runtime. Project-defined tasks discovered from `.datapug.toml`, `pyproject.toml`, `Makefile`, `justfile`, or `.pre-commit-config.yaml` require explicit trust bound to the file's SHA-256 fingerprint.

## Protect a destination

Check the editor's native database, schema, and login separately from the dbt profile, target, and schema. An unresolved profile field is shown as unknown, not inferred from the native connection.

Under **Source → Execution protection…**, protect the native PostgreSQL workspace to allow only one guarded read per Run, or protect a dbt profile output to block warehouse commands on that output across workspaces. These settings are independent. Use a restricted database role in production; a client setting is not a permission boundary.

## Review project-wide edits

1. Under **dbt → Files → Actions**, choose **Format Project** or **Document Project**.
2. Review each proposed file with **Previous** and **Next**. Choose **Apply** to write the changes or **Close** to leave the files untouched. Neither action runs project SQL or invokes dbt.

**Format Project** uses workspace SQL formatting preferences for SQL models in configured model paths. It skips Python models, macros, and tests.

**Document Project** reads current metadata from the connected source and builds a review manifest. Expand a source table or model to see its columns. Pending items update as the planner checks them; a green check indicates documentation review, not a database `NOT NULL` test. The final summary separates source and model changes. Apply checks the catalog and project again before writing the reviewed YAML.

In the Pagila SQLite example, Document Project reads the selected dbt target's project-local database in read-only mode. No separate connection or manual schema refresh is required.

With an AI provider configured and **Allow Schema Refreshes** enabled, Document Project sends source and model metadata to that provider to draft table and column descriptions. Requests include relation and column names and types, not sample rows, model SQL, or project file contents. Review the wording in the file diff before Apply. Apply reuses the reviewed answers; it does not contact the provider again. Without a provider or schema-sharing permission, the review uses the offline behavior described below.

- **Sources:** Offline, missing table descriptions summarize their documented columns, and missing source descriptions summarize their tables. Columns get their DB explorer type, a missing description (using the catalog comment when available), and `config.meta` if neither that nor a legacy `meta` exists. Curated descriptions, tests, and custom metadata stay intact.
- **New source tables:** Discovery stays within schemas that map to a single project source group, or the active target schema when the project has no source groups. Physical model relations are excluded by schema and identifier, including aliases. Ambiguous matches are not proposed.
- **Models:** Each known output is listed. Offline, a pass-through column does not get a copy of its source description; newly computed fields get a description of the transformation and its known inputs. With AI enabled, pass-through fields can receive their own descriptions.
- **Removals:** A complete source inventory or model projection is required. A disconnected or mismatched target, a role that sees only some columns, or a `catalog.json` alone cannot authorize deletion. Check the preview notes for incomplete evidence.

## Run project SQL tools

1. Open **Actions → Project SQL tools** (`\dbt-project-tools`). Choose **Current saved file** or **Git changed files** and enter an absolute path to the project's pinned executable.
2. Choose one tool: **SQLFluff** for configured lint rules, **sqlfmt** for authored dbt model queries, or **pgFormatter** for native PostgreSQL SQL or PL/pgSQL without Jinja. Tools do not run while you type.
3. Choose **Check only** for findings or **Preview fixes for review** for diffs. **Trust and run** executes the tool and its project configuration. Even a SQLFluff check with the dbt templater can run macros, connect to the warehouse, and write logs or artifacts.
4. Use `\problems` to jump to positioned findings. For fixes, review the diffs before **Apply** writes them.

## Serve project documentation locally

1. Under **dbt → Files → Actions**, choose **Generate & Serve Documentation** and enter a port. Projects with package dependencies need their packages [installed first](dbt-runs.md#run-a-selection).
2. Open `http://127.0.0.1:<port>/`. Bundled dbt Core builds from saved files with an offline PostgreSQL profile. You can browse lineage, descriptions, and tests without a warehouse catalog or query execution.
3. Choose **Stop Documentation Server** or exit DataPug. The server exposes only documentation artifacts and configured docs assets, not profiles, logs, or the project directory.
