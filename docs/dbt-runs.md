# Preview, compile, and run dbt models

Choose between an offline SQL preview, a native query, and a dbt command on the project's target.

[User guide](../GUIDE.md)

| I want to… | Use | Destination |
| --- | --- | --- |
| See the rendered query without executing it | **Ctrl+K** | Offline SQL pane |
| Execute rendered SQL without building the model | **Run SQL** | Selected native source |
| See dbt's compiled SQL or preview rows | **dbt Compile**, **Preview Model**, or **Preview CTE** | dbt target; can connect and evaluate project code |
| Materialize a model or run tests | **Run dbt model**, build, or test | dbt target; can write and execute hooks |

## Switch between SQL and dbt

1. On a model, switch to **SQL** to see the rendered query, or use `\dbt` to flip the editor switch. **Ctrl+K** renders in the SQL pane without changing the draft and never invokes dbt.
2. The offline renderer handles Jinja `set`, `if`, `for`, comments, whitespace control, and `var()` with project defaults. It uses manifest relation names for `ref()` and `source()`; literal sources can also resolve from YAML. If a linked model needs dbt to resolve a reference, render a macro, or refresh stale compiled SQL, the switch offers **Compile & Switch**. Only confirming it starts compilation on the dbt target.
3. To execute a **native query**, choose **Run SQL** or press **Ctrl+Enter** in the editor. This renders and executes SQL on the selected source, not the dbt target. It doesn't build, materialize the model, or execute dbt hooks.

Switching is undoable. Compiled SQL is read-only; switching back restores the original Jinja. A literal conversion is editable: SQL-view edits stay in **Pages** until you switch back to dbt, which converts mapped relations to template references and lets the model autosave. The project file badge and path stay visible in either view, even after restoring the page. Disabling dbt leaves the linked draft read-only.

## Compile and preview a model

1. [Open a saved SQL model](dbt-files.md#open-or-create-a-model). In the Run dropdown choose **dbt Compile** and press **Run**, or use `\dbt-compile`. Confirm **Compile**. The read-only compiled SQL opens next to the editable model; it doesn't replace your Jinja.
2. Use **Alt+F12** to jump between matching authored and compiled text, or enter `\dbt-compiled-counterpart` in the authored editor. Pausing to choose a command does not write that command into the model. Generated expressions without a reliable match have no destination. DataPug verifies that the artifact belongs to that invocation, target, and saved model. Navigation is unavailable while the draft differs from its compiled source. Recompile after saving edits or changing the project configuration, profile, or artifacts.
3. For rows, choose **Preview Model** (`\dbt-preview`) or **Preview CTE** (`\dbt-preview-cte`) in the Run dropdown. For a CTE, place the caret inside an unambiguous top-level CTE declaration in the source model. DataPug compiles first if there is no current compiled view. **Actions → Close compiled SQL** dismisses the pane.

Preview runs `dbt show` on the **dbt target**, not the native connection, and doesn't enter native SQL history. It returns at most 100 rows; that limit does **not** bound scan cost. Both compile and preview can connect to the warehouse and evaluate macros. Use a trusted project and target.

### Refresh a missing or mismatched manifest

1. Choose **dbt → Files → Actions → Compile Project** (`\dbt-compile-project`). No open model is required.
2. Review the profile, target, and artifact directory; confirm **Compile Project**. dbt compiles the saved project and writes `manifest.json` and `run_results.json` under `<target-path>/<target>` (for example, `target/dev`). Close the result dialog to refresh metadata.

Project compilation can evaluate macros on the target, but it doesn't run or build models or change the native SQL connection.

## Run a model with dbt

1. Open the model, choose **Run dbt model** in the Run dropdown, and press **Run**. Select the model alone, its ancestors, its descendants, or both.
2. Review the runtime, profile, target, and selection. Confirm **Run model** to materialize it. DataPug saves the open model and runs dbt Core with the workspace target override or profile default; the native connection doesn't change. Use `\dbt-debug` to check the project setup and dbt connection.
3. Watch progress in the dialog. **F8** or **Esc** cancels the process; changes already committed to the warehouse may remain.

DataPug rechecks `profiles.yml` and `dbt_project.yml` before launch. If either changes after review, reopen Run even if the profile and target names stayed the same. The files aren't locked while dbt runs.

| Command | Selection |
| --- | --- |
| `\dbt-run` | Run the selected model file. |
| `\dbt-run-with-deps` | Run the model and its upstream dependencies. |
| `\dbt-build` | Build the model, including applicable tests. |
| `\dbt-test` | Run tests selected for the model. |

### Read a run report

The result dialog lists failed nodes first. Select a node and press **Enter** to open its local SQL or YAML; use **Ctrl+R** to rerun the selection. See [Investigate a failed test](investigate-tests.md) for the separate investigation action.

Use `\dbt-report` for a read-only summary in the output area or `\dbt-results` to reopen the workspace's detailed report. Full output stays in dbt's local log. Artifacts go under `<target-path>/<target>` (`target/<target>` by default), except for runs with [variable overrides](#set-project-variables-or-override-one-run).

## Run a selection

1. On a fresh checkout with package dependencies, choose **dbt → Files → Actions → Install dbt Packages (deps)**. Review the package directory before dbt downloads or replaces dependencies. This doesn't require a database profile.
2. Open `\dbt-selection` and choose run, build, or test under **Command**. Enter a name from `selectors.yml` in **Named selector**, or leave it blank and use **Select** and **Exclude**. For example, select `state:modified+` and exclude `tag:slow`.
3. For state selection or deferral, supply a separate state directory containing `manifest.json`. Deferral uses that same manifest. A selector such as `source_status:fresher+` also needs the previous state's `sources.json` and current freshness results for the reviewed target; preview does not produce them.
4. Choose **Preview nodes** to have the selected dbt runtime list the selection without building it. Review the target and nodes, then choose **Run selection** to execute, or **Copy CLI** to copy the command. The copy omits `--vars` values; supply them privately to reproduce an overridden run.

## Set project variables or override one run

1. Open **dbt → Files → Actions → Edit Project Variables** (`\dbt-vars`). The editor identifies which file owns `vars:`: `dbt_project.yml` or the project-root `vars.yml`. If both define variables, consolidate them in **Files** first.
2. Edit the mapping contents, including nested package scopes, and press **Ctrl+S**. Only the owner file changes; dbt doesn't run. Model completion offers variable names visible to that model's package.
3. To override defaults without editing the project, enter a YAML mapping such as `{lookback_days: 7}` under **Variable overrides** in a model run, build, test, compile, or selection dialog. Leave it blank to use defaults. Do not enter secrets: dbt can record `--vars` values in logs and artifacts.

Overrides apply only to that invocation, unless you rerun the report with **Ctrl+R**, which retains them. Artifacts for overridden runs are kept under `<target-path>/<target>/.datapug-vars` so default artifacts aren't replaced. Model and CTE previews use the same variables as their compiled SQL; recompile to change them. The offline switch and native Run continue to use project defaults.
