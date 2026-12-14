# Preview, compile, and run dbt models

Choose between an offline SQL preview, a native query, and a dbt command on the project's target.

[User guide](../GUIDE.md)

| I want to… | Use | Destination |
| --- | --- | --- |
| See the rendered query without executing it | **Ctrl+K** | Offline SQL pane |
| Execute rendered SQL without building the model | **Ctrl+Enter** or **Run SQL** | Selected native source |
| Query a project-only SQLite workspace | **Ctrl+Enter** on SQL/Jinja, or **Preview SQLite SQL** on a query page | SQLite dbt target via `dbt show`; one query, at most 100 rows |
| See the rows returned by a singular SQL test | **Shift+Enter** in the test editor, or **Actions → Preview test query** | Configured dbt target; one query, at most 100 rows, no model build |
| See dbt's compiled SQL or preview rows | **dbt Compile**, **Preview Model**, or **Preview CTE** | dbt target; can connect and evaluate project code |
| Materialize a model or run tests | **Run dbt model**, build, or test | dbt target; can write and execute hooks |

## Switch between SQL and dbt

1. On the editor toolbar choose **View → SQL** to see the native query, or **dbt** to return to the authored template. Choosing the current view does nothing. `\dbt` switches views from the editor. **Ctrl+K** renders in the SQL pane without changing the draft and never invokes dbt.
2. The offline renderer handles Jinja `set`, `if`, `for`, comments, whitespace control, and `var()` with project defaults. It uses manifest relation names for `ref()` and `source()`; literal sources can also resolve from YAML. If a linked model needs dbt to resolve a reference, render a macro, or refresh stale compiled SQL, the switch offers **Compile & Switch**. Only confirming it starts compilation on the dbt target.
3. With a native source selected, choose **Run SQL** or press **Ctrl+Enter** to execute rendered SQL on that source. In a project-only SQLite workspace, **Ctrl+Enter** or **Run** in the command palette (`\run`) executes the selected SQL/Jinja, or the whole SQL document when nothing is selected, and opens **Results**. This works on query pages, models (including current edits), and singular tests without building models, running tests, or requiring a separate compile click. It ignores the toolbar mode; the selected command button or **Ctrl+Shift+Enter** performs exactly that mode instead. From a README, the query commands do nothing; **Run** on its default mode, or on an empty SQL page, opens the selector in **Runs** without executing a command.

Switching is undoable. Compiled SQL is read-only; switching back restores the original Jinja. A literal conversion is editable: SQL-view edits stay in **Pages** until you switch back to dbt, which converts mapped relations to template references and lets the model autosave. The file tab keeps its path and shows whether you are looking at a saved file, a draft, or an SQL preview. Disabling dbt leaves the linked draft read-only.

## Compile and preview a model

1. [Open a saved SQL model](dbt-files.md#open-or-create-a-model). In the Run dropdown choose **dbt Compile**, or use `\dbt-compile`. Confirm **Compile**. The read-only compiled SQL opens next to the editable model; it doesn't replace your Jinja.
2. Use **Alt+F12** to jump between matching authored and compiled text, or enter `\dbt-compiled-counterpart` in the authored editor. Pausing to choose a command does not write that command into the model. Generated expressions without a reliable match have no destination. DataPug verifies that the artifact belongs to that invocation, target, and saved model. Navigation is unavailable while the draft differs from its compiled source. Recompile after saving edits or changing the project configuration, profile, or artifacts.
3. For rows, choose **Preview Model** or **Preview CTE** beside the compiled SQL, or use the same commands in the Run menu. In the dbt source, place the caret inside a top-level CTE or highlight its declaration, including the comma if convenient. With several declarations highlighted, the last one is previewed. If a compile is needed, confirm it; the preview uses that compile's variables and returns rows from the chosen CTE. The model does not need a final `SELECT`. **Close** returns focus to the source.

Preview runs `dbt show` on the **dbt target**, not the native connection, and doesn't enter native SQL history. It returns at most 100 rows; that limit does **not** bound scan cost. Both compile and preview can connect to the warehouse and evaluate macros. Use a trusted project and target.

For a direct SQLite query, referenced tables and views must already exist. Model materialization settings do not publish the model, and project execution protection still applies. Queries run without opening a dialog and return rows to **Results**. After an error, correct the draft and submit again from the editor. A second submission while the query is running does not start another query or a dbt build. **F5** runs the selected toolbar action in a project-only SQLite workspace, but still runs SQL on a native source; use **Ctrl+Enter** for a mode-independent query shortcut.

Query progress stays in the workspace status, and failures appear in **Results**. Press **F8** or choose **Query Actions → Cancel query** to cancel a running query; no query dialog needs to be closed.

### Refresh a missing or mismatched manifest

1. Choose **dbt → Files → Actions → Compile Project** (`\dbt-compile-project`). No open model is required.
2. Review the profile, target, and artifact directory; confirm **Compile Project**. dbt compiles the saved project and writes `manifest.json` and `run_results.json` under `<target-path>/<target>` (for example, `target/dev`). Close the result dialog to refresh metadata.

Project compilation can evaluate macros on the target, but it doesn't run or build models or change the native SQL connection.

## Run a model with dbt

1. Click the execution arrow or press **Alt+R**. Under **Inspect**, preview or compile a model. Under **Execute**, choose **Build model + tests**, **Run model** or **Test model**. **Run now** invokes the command; **Choose model…** opens the model picker. Choose **Other model scopes** for dependencies or full refresh, or **Project operations** for project commands. Type to filter across all groups. Choosing an action invokes it immediately and sets the repeat button for this page. If a model picker or review opens, finish it before execution. Hover over the repeat button for the command and shortcut.
2. On a saved SQLite singular test, **Build & test** builds its upstream models and runs that test. **Test file** runs only the test against the existing models. Both use the displayed dbt target, not the native connection. Either can execute project hooks or store failures.
3. **Runs** opens automatically. Each node has one row that updates as it runs, passes, fails, or skips. Switching to **Conversations** or closing the sidebar leaves dbt running. **Cancel** stops the active run; changes already committed to the warehouse may remain.

To inspect a singular test, press **Shift+Enter** in its SQL editor. Select a complete query to preview just that selection; otherwise the whole test query runs. `ref()` and `source()` use the selected dbt target. **Results** shows the returned rows, not a dbt pass/fail report. For a test written to return failing rows, **0 rows** means it found none. Referenced tables and views must already exist; preview does not build them.

DataPug checks the saved file, project, target, and execution protection before dispatch. A reviewed custom selection or rerun is refused if its inputs have changed. The files aren't locked while dbt runs.

| Command | Selection |
| --- | --- |
| `\dbt-run` | Run the selected model file. |
| `\dbt-run-with-deps` | Run the model and its upstream dependencies. |
| `\dbt-build` | Build the model, including applicable tests. |
| `\dbt-test` | Run tests selected for the model. |
| `\dbt-run-full-refresh`, `\dbt-build-full-refresh` | Reviewed `--full-refresh` run or build on the open model. |
| `\dbt-seed`, `\dbt-snapshot` | Run standalone `dbt seed` or `dbt snapshot` on the workspace target. |
| `\dbt-source-freshness` | Run `dbt source freshness` and surface freshness badges in Lineage. |
| `\dbt-run-operation` | Invoke a dbt macro with optional `--args`. |

### Read a run report

Open **Runs** with **Alt+3**, `\dbt-report`, or `\dbt-results`. Select a previous run from the **Run:** dropdown. Click a failure to inspect its details. **Enter** opens the verified local definition. **Ctrl+click** opens a failed test's executed SQL without running it, or opens the definition for other nodes. Changed or missing definitions are not opened.

The startup messages stay at the top while nodes and diagnostics scroll below. **Elapsed** is wall-clock time for the whole run. Each finished node shows its dbt execution time and the number of rows its adapter reported affecting. **Rows reported** adds the available counts; it is not a table size. A dash means no value was reported, and `0` means zero. DataPug does not query tables to fill in missing counts.

Completed, failed, and cancelled runs keep their classified output across restarts. Recent runs from this session may also offer **Rerun** or [**Investigate**](investigate-tests.md). Restored history cannot execute commands or authorize database reads. Raw dbt logs stay in the project; run history does not store raw stdout, variable values, query results, or credentials.

## Run a selection

To use a different output for just this selection, press **Alt+E**, highlight the output, then choose **Use once in Run selection…**. The selection form shows that destination. Your workspace target and native SQL connection don't change.

1. On a fresh checkout with package dependencies, choose **dbt → Files → Actions → Install dbt Packages (deps)**. Review the package directory before dbt downloads or replaces dependencies. This doesn't require a database profile.
2. Choose **Alt+R → Choose dbt resources…**, **Custom…** in Runs, or `\dbt-selection`. In the right panel choose run, build, or test under **Command**. Enter a name from `selectors.yml` in **Named selector**, or leave it blank and use **Select** and **Exclude**. For example, select `state:modified+` and exclude `tag:slow`.
3. For state selection or deferral, supply a separate state directory containing `manifest.json`. Deferral uses that same manifest. A selector such as `source_status:fresher+` also needs the previous state's `sources.json` and current freshness results for the reviewed target; preview does not produce them.
4. Choose **Preview nodes** to have the selected dbt runtime list the selection without building it. Review the target and nodes, then choose **Run selection** to execute, or **Copy CLI** to copy the command. The copy omits `--vars` values; supply them privately to reproduce an overridden run.

If a selector definition or saved project inputs change after preview, preview the selection again before running. The sidebar lists at most 500 nodes. Lineage checks the complete selection, including nodes beyond that display limit, and asks you to narrow scopes over 20,000 nodes.

## Set project variables or override one run

1. Open **dbt → Files → Actions → Edit Project Variables** (`\dbt-vars`). The editor identifies which file owns `vars:`: `dbt_project.yml` or the project-root `vars.yml`. If both define variables, consolidate them in **Files** first.
2. Edit the mapping contents, including nested package scopes, and press **Ctrl+S**. Only the owner file changes; dbt doesn't run. Model completion offers variable names visible to that model's package.
3. To override variables for a materialization or test, use **Custom selection…** in Runs. Enter a YAML mapping such as `{lookback_days: 7}` under **Variable overrides**. Compile also accepts overrides. Leave the mapping blank for project defaults. Do not enter secrets: dbt can record `--vars` values in its own logs and artifacts.

Overrides apply only to that invocation. **Rerun** retains the same variables and rechecks the original plan. Artifacts for overridden runs are kept under `<target-path>/<target>/.datapug-vars` so default artifacts aren't replaced. Model and CTE previews use the same variables as their compiled SQL; recompile to change them. The offline switch and native Run continue to use project defaults.
