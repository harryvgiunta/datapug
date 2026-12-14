# Edit dbt models and project files

Open or create a model, edit its YAML, and review local changes without running dbt.

[User guide](../GUIDE.md)

## Open or create a model

1. [Open your project](dbt-projects.md#open-an-existing-project). In **dbt → Files**, expand a model folder and select a file to open it.
2. Choose **Actions → New Model** (`\dbt-new-model`), or **Add new model** in a folder. Choose **Add Manually** to enter a filename and optional SQL. For example, `survey/model_name` creates `models/survey/model_name.sql` with the default model path. Folder actions use the selected folder.
3. Choose **Create** to save and open the file. Or choose **Add with AI** at the first screen to open a fresh chat with no page attached. Describe the model or paste a sample query; review the proposed file and any missing source declarations together. Neither path runs SQL or dbt.

### Explorer actions for other files

From any page in the active dbt project, including `README.md`, open **Actions → Project Actions** to create a file, edit variables, open Project Home, or use the project tools listed under **dbt → Files → Actions**. You don't need to switch to a SQL page or type a backslash command. Opening the menu doesn't run anything.

Use **New File** (`\dbt-new-file`) for a project-relative filename. **Add new model** and **Add new macro** create `.sql` files in the chosen folder and accept subfolders. For a standalone SQL test in a test folder, choose **Add new test → New SQL test…**. Existing analysis, snapshot, and seed folders also offer manual creation.

For an AI-drafted singular test or macro, enter a filename, choose **Add with AI**, describe the task, then choose **Generate**. Review or edit the draft before **Create**. See [AI assistance](ai.md) for chat-based model creation.

## Save, close, and follow references

SQL models, data tests, and project YAML autosave after a short pause or when you switch pages. **Pages** remembers open files and unsaved drafts. Removing a page doesn't delete the file. Applying a dbt draft in chat updates the affected files without switching explorer tabs or opening another page.

Press **Ctrl+S** to write the current draft, including a newly generated properties file you haven't edited yet. If the disk version changed, DataPug keeps your draft in Pages and reports the conflict instead of overwriting the file.

Pending [assistant edits](ai.md#ask-about-a-page-dbt-project-or-local-function) appear inline on the raw file. Apply one edit or the remaining edits in this file. Skipping an edit keeps it pending. None of these actions stages anything in Git.

| From the editor | Action |
| --- | --- |
| SQL model | **Actions → Model properties** opens properties YAML at the model entry, or a new YAML draft beside the model if none exists. |
| A literal `source()` or `ref()` | **Ctrl+click** opens its local source YAML or model. Use **F12** at the caret if the terminal doesn't forward modified clicks. |
| A reference or model output column | **Shift+F12** (`\dbt-references`) finds statically resolved uses of a `ref()`, `source()`, macro, `doc()` block, or column. On an output column it follows downstream uses. **Enter** opens the selected usage. Dynamic or unresolved calls do not count as references to the enclosing model. |
| Any linked project file, including `README.md` | Click **[x]** beside the filename, choose **Actions → Close File**, or press **Alt+W** in the editor. Close returns to the most recently used query or file still open in this workspace. If none remain, the editor shows **No files open**. Reopen the draft from **Pages** or the file from **dbt → Files**. |

## Edit YAML and add tests

Choose **Sheet** or press **Alt+Y** in a `.yml` or `.yaml` file. Use the arrows or **Tab** to move. Type to replace a cell, or use **Enter**, **F2** or a double-click to edit. **Enter** commits, **Esc** cancels, and **Ctrl+Z** undoes a change. **Delete**, then **Y**, removes the selected row.

- **Project settings:** `dbt_project.yml` shows folders, project values and model settings. Edit the **Value** column. Use **Insert** to add a sibling setting or another folder. **Tests** (**Alt+T**) opens the model picker here, not a list of project settings.
- **Tests:** In **dbt → Files → tests → Add new test**, select a model. The sheet finds its row in shared properties or opens a draft beside the model. A dash means there is no column or test. Type into a blank row to add a test, or use **Insert** on an existing row. Choose a suggested model, column or test with the arrows and **Enter**, or type a column or custom test name. Use **Tab** to enter details like `paid, void` or `customers.id`. **Alt+C** adds a column. **Alt+T** switches between tests and fields.
- **Source tables:** Select a source and press **Alt+C** to add a table. Type its name and press **Enter**, or **Tab** to enter a physical name or `identifier=raw_orders; description=Orders` first. **Esc** ends repeated entry. Select a table and use **Alt+C** to add columns.
- **Paste:** Copy a column of values from a spreadsheet and paste into **Value**, or paste **Test** and **Details** together. A block must fit existing rows. If a value is invalid, none of the block is applied.

When a new test row is complete, submit it or pause for a few seconds to save. The column, test and details are written together. Incomplete rows stay out of the YAML. Press **Esc** to cancel unfinished entry.

The **Test** menu includes the four built-in column tests, [custom generic tests](https://docs.getdbt.com/best-practices/writing-custom-generic-tests) from `tests/generic/` and `macros/`, and installed tests like `dbt_utils.unique_combination_of_columns`. DataPug respects configured test, macro and package paths. Use the model row for table-level tests and a column row for tests that take `column_name`. Type to filter, **Ctrl+Space** to reopen choices, or enter a name manually. Opening the picker refreshes definitions without running dbt. **Add Column Test** offers the same column tests with a YAML preview.

For example, select `exclude_ceo_not_null` on `manager_id` **instead of** an unconditional `not_null`. If its SQL reads `var('ceo_employee_id')` directly, leave **Details** blank. For a test that takes extra arguments, enter them in **Details**, for example `arguments.exclude_column=employee_id; arguments.exclude_value="{{ var('ceo_employee_id') }}"`. Double-quote values containing punctuation. Omit optional arguments to use their dbt defaults. **Alt+T** opens **Fields** for more complex settings.

Finish or cancel a new table before starting project search and replace. If a Git update changes the file while you're entering a table, the sheet keeps your unfinished entry.

Switching views without editing doesn't change the YAML. Incomplete YAML, anchors, aliases, custom tags, and other constructs the form can't preserve stay in raw text. Private `profiles.yml` files and generated directories are excluded from the explorer.

## Rename a model or output column

1. Open the model. For a model rename, press **F2** or choose **Actions → Rename Model**. For a SQL model's output column, put the caret on its name and choose **Actions → Rename output column at caret**, or press **Shift+F2** (`\dbt-rename-column`).
2. Enter the new name and choose **Preview Rename**. For a model, its existing file extension is optional: `top_5_custies` and `top_5_custies.sql` both rename a SQL model to `top_5_custies.sql`. The preview lists the file move, local references, and supported metadata edits, including properties and selectors. A column rename lists the definition, resolved downstream uses, and supported YAML edits without moving the file. Inherited output names change downstream; explicit aliases keep their names.
3. Choose **Apply Rename** to recheck the project and write the edits. No packages or warehouse relations change, and dbt does not run.

A model rename is blocked by versioned models, unresolved dynamic `ref()` calls, or unsaved dbt drafts that could affect the result. Ambiguous column bindings, name collisions, or unsupported column metadata block a column rename. Indexing and both rename commands honor `.dbtignore` and project-local `.gitignore` files, including nested rules, regardless of Git tracking. Apply rechecks the ignore rules and files involved.

## Move a model

1. In **dbt → Files → Actions**, choose **Move Model** (`\dbt-move-model`) and select a SQL or Python model.
2. Enter a project-relative destination folder, such as `models/survey`. Choose **Preview Move**, then **Apply Move**. Apply creates missing folders, and open pages follow the file. An unsaved source draft or occupied destination blocks the move.

The filename and contents stay the same. Check folder-specific dbt settings and path selectors yourself; Move doesn't rewrite them. If a source mapping changes, switch a stale SQL preview back to the authored dbt draft and render it again before running it. For downstream effects, see [Review the impact of a change](lineage.md#review-the-impact-of-a-change).

## Delete a model

Open a SQL or Python model and choose **Actions → Delete Model**. To choose a model without opening it, use **dbt → Files → Actions → Delete Model**. Check the path, then choose **Delete Model** to confirm.

Only the local model file is deleted. Its linked Pages remain as unlinked drafts; editing them won't recreate the file. Unsaved or stale edits to the model block deletion. Review any `ref()` calls, tests, or properties YAML that still name it. DataPug doesn't run dbt or drop a table or view.

You can delete a file while its AI edits await review. Deleting it in DataPug or removing it on disk after the AI write ends review for that file only. **Revert All** won’t recreate it. If the AI itself deleted a file, that deletion stays in review so you can accept or revert it.

## Delete a folder

Highlight a subfolder in **dbt → Files** and press **Delete**, or choose **Delete Folder** from **dbt → Files → Actions** or **Actions → Project Actions**. Review the folder path and any listed files or subfolders inside it, then choose **Delete Folder** to confirm.

Configured dbt roots (such as `models`, `tests`, and `macros`), excluded directories, nested projects, ignored paths, and folders containing hidden or non-editable files cannot be deleted from DataPug. Linked Pages for deleted files remain as unlinked drafts; editing them won't recreate the files or folder. Unsaved, stale, or uncreated drafts inside the folder block deletion. DataPug doesn't update references elsewhere, run dbt, or drop database objects.

## Create a data test or unit test

**To find failing rows:**

1. Choose **dbt → Files → Actions → Create Data Test** and write the query. **Ctrl+Space** suggests local models and columns without a connection.
2. Save the `.sql` file under `test-paths` (`tests/` by default), outside the reserved `generic/` and `fixtures/` folders. Open it from the explorer. Tests declared in properties YAML stay in YAML.

**To test a model with synthetic rows:**

1. Open the model and choose **Create Unit Test for This Model** (`\dbt-create-unit-test`). Enter `given` inputs and `expect` rows, then review and create the YAML.
2. Put the caret in the YAML entry and choose **Run Unit Test at Cursor** (`\dbt-run-unit-test`). Review the target before running.

Already have a failed test? [Follow a failing key](investigate-tests.md).

## Search and replace across the project

Use **Actions → Search & Replace** (`\dbt-search`) or click **Project Search** from the in-file Find bar (**Ctrl+F**) to search across project dbt files and editable companion files with optional regex, case sensitivity, and glob filters. `.dbtignore` rules are honored. Choose **Preview Replace** to inspect per-file diffs, toggle individual files on or off, and **Apply** with conflict checks against disk revisions, dirty drafts, and AI review locks.

## Manage dbt exposures

1. Use **Actions → dbt exposures** (`\dbt-exposures`) to browse exposures, validate metadata and `depends_on` references offline, filter by owner, maturity, tag, or transitive upstream resource, or trigger upstream builds/tests (`+exposure:<name>`).
2. Choose **New Exposure…** (`\dbt-new-exposure`, or **Create Exposure…** from selected nodes in **Lineage**) to create or edit exposures with an exact `ref()`/`source()`/`metric()` picker and reviewed YAML diff. Editing preserves non-form metadata (`meta`, `config`, custom keys) and comments. Renaming or deleting reports matching `selectors.yml` references, including structured `method: exposure` definitions.

## Companion and task-definition files

DataPug allows viewing, editing, and manually creating explicitly allowlisted non-secret companion files—including `.sqlfluff`, `.sqlfluffignore`, `.gitignore`, `.dbtignore`, `.env.example`, `pyproject.toml`, `requirements*.txt`, `Makefile`, `justfile`/`.justfile`, `.pre-commit-config.yaml`, `.datapug.toml`, `.github/workflows/*.yml`, and non-secret scripts. These files stay strictly excluded from AI context and dbt YAML indexing; private files such as `profiles.yml`, `.env`, keys, and credential JSON remain blocked.

## Sync, commit, and review changes with Git

Open **Git** beside **Runs** in the right sidebar. If the project isn't in a repository, choose **Initialize Git…**. Uncheck the initial commit option if you want to choose your first files yourself.

1. In **Changes**, focus a file to see its full path. Short names include just enough folders to distinguish files. Click a filename or press **Enter** to inspect it. Focus or hover over a row to reveal **Stage**, or press **Space**. **Stage all** stages eligible saved project changes, skipping unsaved drafts, private paths such as `.env` and `profiles.yml`, and files outside the project. Save a draft before staging it. This is a path filter, not a scan for secrets in file contents.
2. Check **Staged**. If a file appears twice, **Earlier version** is the version in the next commit. **Newer edits not staged** stay out unless you stage again. **Saved diff** in Changes compares the index with the saved working file. Select a staged file to compare `HEAD` with the index, or choose **Review staged** to inspect the whole commit. The unified diff shows additions in green (`+`) and deletions in red (`-`). Each `@@` header gives the old and new line ranges. **Back** returns to the same row. **Unstage file** removes only the chosen path from the commit without undoing edits; in a multi-file review, choose a path first. **Continue to message** focuses the composer without committing.
3. With files staged, enter a message and choose **Commit … locally**. Unstaging everything hides the message but keeps your text for when you stage again. No files are added automatically. If another tool staged protected or outside-project files, use **More…** to review and unstage them. Resolve merge conflicts before committing.
4. **Push** shares local commits shown in the ahead count; **Publish** sets up tracking on the first push. Committing never pushes. **Pull** only fast-forwards. **Refresh** rechecks local status; it doesn't fetch from the remote.

### Full repository controls

Choose **More…** or the branch name in the sidebar to open the advanced dialog.

1. Click the footer's branch and **clean** or **dirty** indicator, or press **Alt+G**, inside a Git worktree. The dialog shows your branch, remote/upstream ahead-behind status, last fetch freshness, and staged, working-tree, and untracked paths (even outside a nested project). Press **Enter** in Changes for the saved unstaged diff, or in Staged for the version going into the next commit. Status updates after saves and checks for external changes every 15 seconds; **Refresh** (**F5**) checks immediately.
2. **Stage and commit:** Use **Stage** (**s**) or **Unstage** (**u**), or press **Space** on a file in either group. In this full dialog, **Stage all** uses saved project files on disk, even when a warning lists newer unsaved drafts. **Unstage all** applies to the entire repository. Choose **Review staged**, enter a message and commit locally—real Git hooks and commit signing are preserved. Use **Discard…** (with confirmation) to revert unstaged working-tree edits to a tracked file; Discard never deletes untracked files.
3. **Branch, sync, and PRs:** Create or switch local/remote tracking branches, pick a remote when multiple remotes exist, **Fetch**, **Pull (`--ff-only`)**, and **Push** (or **Publish** for an unpublished branch). Pull halts safely on divergence without mutating `HEAD`. When GitHub CLI (`gh`) or GitLab CLI (`glab`) is installed on `PATH`, **Create PR…** and **PR Checks** open pull/merge requests and inspect CI status directly.
4. **Interactive recovery:** Choose **Terminal…** to hand off to an interactive command in the same terminal (prefilled with the relevant recovery command such as `git pull --rebase` or `gh auth login` after a failed operation). Returning to DataPug reconciles updated files and Git status while preserving divergent editor drafts.
5. For the active file, **Actions → Git Diff** takes you to pending edit controls when present; otherwise it shows staged, working-tree, and unsaved changes. Use **Git diffs → On / Off** beside **View**, or press **Alt+Shift+G**, to toggle the inline comparison with `HEAD`. You can set this before making your first edit. Pending edits take display priority. Selection, copying, undo, and saving use only your draft. Above 128 KiB or 2,000 lines, use the full Git Diff for the Git comparison.

If the file changes on disk, autosave keeps your draft without overwriting the external edit. **Actions → Reload File from Disk** loads the new baseline; **Undo** can recover your previous editor text.

For editor feedback, see [dbt editor assistance](dbt-editor.md). For reviewed project-wide edits, see [project tools](dbt-projects.md#review-project-wide-edits).
