# Open and configure a dbt project

Open a checkout or create an empty project, choose where dbt runs, and review project-wide changes before applying them.

[User guide](../GUIDE.md)

## Open an existing project

1. From the project directory or any subdirectory, run `datapug .`. If you run DataPug from its own source checkout, use `uv run datapug <project-directory>` instead.
2. DataPug finds the nearest `dbt_project.yml`, opens **dbt → Files**, and restores that project's workspace and drafts. It does not connect a native SQL source or run dbt at startup.
3. [Open a model](dbt-files.md#open-or-create-a-model) to start editing. A native connection is optional. SQLite projects preview queries and models on their dbt target. For PostgreSQL, choose **Source → Link / open PostgreSQL…** or press **Ctrl+Enter** on a query. Choose a saved connection or **Connect using this dbt target…**. Review the server, login, SSL mode, schema and password source before connecting. The SQL workspace restores its own drafts; the project-only draft stays where it was. Neither runs.

For a profile connection, DataPug remembers the named output and public connection details. It doesn't copy the password to the keyring. On reconnect, review the profile again. A changed database, server, user, schema or SSL mode requires opening a new workspace. Simple literal and standalone `env_var()` fields are supported. For missing or unsupported passwords, enter a session password in the masked field. For unsupported routing or authentication options, use a separately configured connection. DataPug won't evaluate project Jinja or silently drop role, search path or certificate requirements to log in.

**Starting in a data-source workspace instead?** Leave dbt off for standalone SQL. To link a project, turn on **Settings → Workspace Settings → Enable dbt**. Choose **Open & Save Project Home**, select **Reuse a saved project…** or enter the directory containing `dbt_project.yml`, and save. **Project Home** in the dbt explorer reopens these settings. Turning dbt off hides its tools and stops project-file autosave without removing drafts from **Pages**.

## Create an empty project

1. Choose **Settings → Workspace Settings → New dbt project**. You don't need to enable dbt first.
2. Use the current connection, choose a saved connection, or select **Add target…** in the target list. To start offline, choose PostgreSQL, DuckDB for local Parquet, or Cloudflare D1. No table or input is required.
3. Enter an empty directory or a new directory under an existing parent, then enter the project name. Press **Enter** in the name field or choose **Create**.

DataPug opens a blank query with dbt enabled. The project has empty `models/` and `tests/` folders, a `dbt_project.yml`, a `.gitignore`, and a `README.md` with setup instructions. PostgreSQL and DuckDB projects include a credential-free `profiles.yml.example`. D1 requires an adapter that explicitly supports remote Cloudflare D1, not `dbt-sqlite`. Creation never overwrites existing files or runs dbt.

If no AI provider is active, enter the provider details and choose **Save & use**, or press **Esc** or **Skip to workspace** to start writing SQL. An active provider skips this form. Creating the project does not contact a provider.

## Choose the dbt profile, target, and runtime

Open **dbt → Project Home**. Workspaces using the same checkout share the profiles path, runtime and default sources YAML. The target, native connection, drafts, history and whether dbt is enabled stay separate. If older workspaces have conflicting project paths or runtimes, review and save the shared choice in **Project Home** before linking them.

| Setting | What to choose |
| --- | --- |
| **Path to dbt Profiles** | A private `profiles.yml` or its directory. If blank, DataPug looks in `DBT_ENGINE_PROFILES_DIR`, `DBT_PROFILES_DIR`, the project directory, then `~/.dbt`. |
| **Workspace dbt target** | Choose an output or leave blank to follow `DBT_ENGINE_TARGET`, then `DBT_TARGET`, then the `target:` of the profile named by `dbt_project.yml`. If the default can't be resolved, select a literal output. **Check Setup** shows the resolved path, available outputs and whether the PostgreSQL route matches your native connection. **Run dbt debug…** tests the profile and runtime through a confirmation dialog. |
| **Use `uv run dbt`** | Toggle on in **Project Home** or **Settings → Workspace Settings** to run dbt commands through `uv run dbt` in the dbt project directory. DataPug clears its own ambient virtualenv variables and pins `UV_WORKING_DIR` to the project so `uv` uses the project's own environment cleanly. |
| **dbt Runtime Override** | Leave blank for automatic selection, or enter an absolute or project-relative path to a dbt executable or Python environment (or `uv run dbt` / `uv:dbt-sqlite`). **Check Setup** shows the resolved runtime. |

**Run model**, build, test, compile, preview, and managed terminal `dbt` commands all use the same runtime. With **Use `uv run dbt`** off and no runtime override, DataPug tries the project's `.venv` or `venv`, the active virtualenv or Conda environment, `PATH`, then bundled dbt Core. SQLite still defaults to the isolated `uv:dbt-sqlite` runtime.

To enable `uv run dbt` for a checkout in source control, add this to `.datapug.toml` beside `dbt_project.yml`:

```toml
[dbt]
runtime = ["uv", "run", "dbt"]
```

A saved **Use `uv run dbt`** toggle or **dbt Runtime Override** takes priority over `.datapug.toml`, which takes priority over automatic selection. Only the command above is supported in `.datapug.toml`, not arbitrary shell commands. Explicit choices never silently switch to another runtime. On launch, uv can sync the project's dependencies and lockfile; DataPug makes bundled dbt available last on `PATH` and still supplies the workspace profile, target and selection.

Set credentials and routing variables **before starting DataPug**, or use your private `profiles.yml`. Reviewed dbt commands inherit DataPug's process environment; they do not source activation scripts or load `.env` files from the project or a parent directory. For PostgreSQL targets, native failure investigation and materialization comparison verify literal or standalone non-secret `env_var()` routing fields without evaluating arbitrary Jinja or reading passwords.

### Create a profile from PostgreSQL

Choose **Settings → Workspace Settings → Create dbt profile / add output…** (or open **Project Home** and click **Create profile / add output from this PostgreSQL connection…**) on a PostgreSQL workspace. Review the target, build schema, threads and password variable **name**, then choose **Save & debug…**. The build schema can differ from your native SQL schema. **Save only** skips the connection check.

If the variable isn't set, **Use connection password & run** lets dbt use the paired PostgreSQL login for this session. For an existing DataPug profile, run `\dbt-debug` in the paired SQL workspace. Only approve if you trust the project and runtime: dbt receives the password in its own process environment. Approval is for that workspace, project, runtime and unchanged target only. It doesn't change your shell, write the password to YAML, or apply to terminal commands or AI requests. To use a different password or run standalone dbt, set the variable privately before launch. An existing environment variable takes precedence.

DataPug creates a standard `profiles.yml` under its private data directory, outside the project. It shows the exact path before saving. For standalone dbt, use `--profiles-dir` with the containing directory. Adding another output keeps the first default. DataPug won't replace existing targets, modify a hand-edited profile or rewrite `~/.dbt/profiles.yml`.

### Switch environments

Press **Alt+E**, click the dbt destination on the editor toolbar, or enter `\dbt-target`. Highlight an output, then choose:

- **Enter** to switch dbt only. **Ctrl+Enter** still queries the same native PostgreSQL connection. **Follow dbt default** clears the workspace selection.
- **Switch dbt and SQL workspace…** to pair this target with a saved PostgreSQL workspace or connect from the output. DataPug remembers each pairing and preselects it next time. Opening a different workspace restores that workspace's drafts, not the current editor text.
- **Use once in Run selection…** to [preview and run a selection](dbt-runs.md#run-a-selection) on the highlighted output without changing either default. Check the destination before previewing. Rerun uses the reviewed output again.

**Esc** cancels. Switching alone never runs a draft or starts a build. A production SQL workspace can stay dbt-free even if you use the same checkout for dev and staging.

## Run terminal commands and project tasks

Use **Terminal command…** (`\run-command`) to stay in one terminal without losing workspace state:

- **Non-interactive (stream in Runs):** runs a command with sanitized streamed output and cancellation in the **Runs** panel.
- **Interactive (suspend TUI):** suspends DataPug, hands the active terminal session to a command or interactive shell, then resumes and automatically reconciles modified files, Git state, and dbt metadata while preserving dirty drafts.

Before launch, the dialog displays the active dbt runtime, target, and profiles directory. Commands inherit the resolved dbt environment (`PATH`, `VIRTUAL_ENV`, `DBT_PROFILES_DIR`, `DBT_TARGET`). Project-defined tasks discovered from `.datapug.toml`, `pyproject.toml`, `Makefile`, `justfile`, or `.pre-commit-config.yaml` require explicit trust bound to the file's SHA-256 fingerprint.

In a dbt project, a command starting with `dbt` or `dbt.exe` uses the active runtime. In **both modes**, DataPug checks the selected profile output before starting a warehouse command, including on **Rerun** and for trusted tasks. For example, `dbt run --target prod` checks `prod` even if the dialog shows `dev`. If DataPug cannot verify the destination, check the working directory, profile and target. Supply each routing option once, immediately after the subcommand, with a literal value.

This check does **not** cover commands you type inside an interactive shell, scripts or wrappers such as `make`, or an executable invoked by path. Use restricted database credentials for those commands too.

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
