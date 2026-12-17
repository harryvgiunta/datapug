# Work with pages, results and keyboard shortcuts

Keep a draft handy, compare results across runs, and find the shortcut for the pane you're using. [User guide](../GUIDE.md)

## Open, pin or close a page

1. Click **+ Query** (**+** in narrow windows) in the file-tab bar or press **Ctrl+N** to open a blank query without running SQL. The old draft stays in **Explorer → Pages**. Pages, functions, history and conversations belong to the current connection.
2. Select a page. Pages stay in creation order, oldest first, even when filtered. Press **Up** on the first row or in an empty list to focus search; **Down** returns to the list.
3. Use **⋯** beside page search to duplicate or copy the current SQL query, ask AI to document the current query, or remove the highlighted page. Removing a page does not delete a project file.
4. Click an open tab or use **Ctrl+PageUp** and **Ctrl+PageDown** to cycle. Click **×** (**Alt+W** in the editor) to close the tab but keep its draft. Closing a background tab leaves the active editor and caret alone. Closing the current tab returns to the most recently used open tab on this connection.

After the last page closes, the editor shows **No files open**, even if you switch connections or restart. Select a saved page or use **+** or **Ctrl+N** to start a new query. An untouched startup scratch does not count as an open page after you open a file.

## Keep or close a result

1. Run a native SQL batch with **Ctrl+Enter** or **F5**. Each statement gets a tab (**Results 1**, **Results 2**, …) with its row count and timing after a successful run. You can select cells, copy them or export results to CSV, Parquet or Excel. In a project-only SQLite workspace, use **Ctrl+Enter** to preview the query without building a model; **F5** performs the selected toolbar action.
2. Choose **Keep snapshot** (**Keep** in narrow windows) before running again. On **Results 1** this creates a separate snapshot; on another result, it keeps that tab. Look for **◆**. The next run replaces unpinned results.
3. To remove just the selected result, choose **Close tab** (**Tab ×** in narrow windows) or press **Ctrl+W**. To hide output *without losing tabs*, choose **Hide output** (**Hide** in narrow windows) or press **Esc** with results focused. Esc clears a grid selection first. Type `\results` in the editor to reopen output.

## Arrange the workspace

**RUN SQL** queries the current source, or previews a query on a project-only SQLite target. Selecting a dbt command does not change what **Ctrl+Enter** does in the SQL editor. Hover or focus a run button for its shortcut. **SQL selection** means only the highlighted SQL will be submitted. **Alt+R** opens the command list; a dbt command repeats on the target next to it. Use the footer source picker to change workspaces and **Alt+E** to choose a dbt target. Open or failed transactions remain visible; hover for routine connection details.

Results starts open below the editor, including at 80×24. Closing output keeps it hidden the next time you start DataPug. On compact terminals **Focus** gives the editor the space normally reserved for results. **Split** restores both panes. Running a query maximizes output; **Alt+2** switches between results and editor without losing your place. Very short terminals show one surface at a time. **Alt+1** toggles Explorer.

Drag a vertical divider to resize Explorer or the right sidebar. Click **[x]** beside either pane’s tabs to close it. Its icon appears in the header: **◧** below DataPug for Explorer, **◨** on the right for the sidebar. Click the icon to reopen the same tab.

In a dbt project, **AI Edits** and **Git** sit beside **Conversations** and **Runs**. Select a review tab to see its full file list. Click a file or select it and press **Enter** to open it.

- **AI Edits** includes proposals from open conversations and files already written by AI that still need review. Review proposals inline before applying; for written changes, accept, revert or ask for a follow-up.
- **Git** separates **Changes** from **Ready to commit**. Click **+ Add** on a file, review **Staged diff**, enter a message and click **Commit**. Use **Push** separately to share the commit. A file with newer edits can appear in both lists but counts once in the tab. Accepting an AI edit does not commit it. [Git workflow and safeguards](dbt-files.md#sync-commit-and-review-changes-with-git).
- **dbt selector · all** starts with just the changed dbt resources in that list. You can add dependencies or downstream models and copy the command. Apply proposals and save drafts before running the build. Opening a selector never applies an edit or starts a run.

Drag the **Output** heading or the line beside it up to grow results, down to shrink them. You can also press **Up/Down** on the divider or **Alt+Up/Down** in results. Hold **Shift** to move five rows. When results are maximized, drag down or press **Alt+Down** to bring the editor back if both panes fit.

Open **Actions** (**F10** or **More** on small screens) and type to filter commands for the current selection, document or workspace. On a resolved model output, **Trace column in Lineage** follows that column. **Investigate failed test** explains what is missing if the selected failure cannot be investigated. For example, search for `uses` on a model to find references. **Backspace** edits the filter; **Ctrl+U** clears it. **Enter** chooses, **Esc** backs out. In a narrow editor look for **Format SQL** here. **Document page with AI** asks your configured provider for a query title and description in the background.

Backslash commands are editor actions, not SQL clauses. You can use one mid-query: only the command is removed. Text inside SQL strings and comments is left alone.

## Shortcuts by task

### Run and inspect SQL

| Keys | Action |
| --- | --- |
| **Ctrl+K** or **F6** | Preview expanded SQL without executing it. |
| **Ctrl+Enter** | Run selected SQL/Jinja or the whole draft, regardless of toolbar mode; reads are paged on native sources. Sends chat when its composer is focused, or previews a function in the function editor. |
| **F5** | Run SQL on a native source, preview the function in its editor, or run the selected toolbar action in a project-only SQLite workspace. |
| **Shift+Enter** in a dbt singular SQL test | Preview the selected query or the whole test on its dbt target; show rows in Results without building models. |
| **Shift+F5** | Run one guarded read-only statement. |
| **Ctrl+Shift+Enter** | Run the selected toolbar action, using the command shown on the toolbar; select a dbt run, build, test or compile mode explicitly. |
| **Ctrl+Shift+F5** | Request native execution instead of guarded paging. |
| **F8** / **Shift+F8** | Cancel a connection or running query / revisit the latest query error in an unchanged draft. |
| **Ctrl+Right** / **Ctrl+Left** | Fetch the next / previous page in a result grid. |
| **F9** / **F12** | Inspect a field or relation / jump to a known relation definition. |

While the full Lineage graph is in front, **F10** cannot run a statement from the hidden editor. Use **M** for graph actions or return to SQL first.

### Edit, find and fold

| Keys | Action |
| --- | --- |
| **Ctrl+A** | Select the draft in an editor or chat composer. |
| **Alt/Option+Left / Right** | Move by word. |
| **Alt/Option+Up / Down** | Move by page, or scroll completion details when they overflow. |
| **Tab** / **Shift+Tab** | In a snippet, move between fields (**Esc** exits). Otherwise **Tab** accepts a highlighted suggestion by default, or indents when there is none. **Shift+Tab** dedents the query line or selection. |
| **Ctrl+F** | Find literal text on this page. **Enter** / **Shift+Enter** in Find move between matches. **Tab** moves to **Replace with**; **Enter** there replaces the selected match. **Replace All** changes this page in one undo step. Leave the replacement empty to delete matches. **Esc** returns to the editor. |
| **Shift+F7** / **F7** | Fold or expand the section at the caret / all sections. **F7** expands if any section is folded. |
| **Ctrl+Shift+F** | [Format the selection or whole draft](#format-sql). |

Click once to place the caret, twice to select a word bounded by whitespace (`orders.order_id` stays together), or three times to select the logical line, including indentation but not its newline. **Enter** carries indentation to the next line.

Drag to select a range, or click one end and **Shift+click** the other. Further Shift+clicks move the second end, even across lines. **Option+click** (**Alt+click**) also extends a selection in editors and text fields when your terminal keeps Shift for itself.

- **WezTerm:** To send Shift+click to applications, set `config.bypass_mouse_reporting_modifiers = 'SHIFT|ALT'` before `return config` in `~/.wezterm.lua` and reload the configuration. Use **Shift+Option** for [terminal selection](https://wezterm.org/config/lua/config/bypass_mouse_reporting_modifiers.html) instead.
- **Ghostty:** Leave [`mouse-shift-capture`](https://ghostty.org/docs/config/reference#mouse-shift-capture) at its default so DataPug can request Shift+click. The value `never` blocks the request.

Fold arrows beside line numbers also toggle sections. Folding changes only the view: Find reveals hidden matches, and copying or running a selection includes folded lines.

### Move between tools

| Keys | Action |
| --- | --- |
| **Ctrl+O** / **Ctrl+,** | Add PostgreSQL, Cloudflare D1 or local Parquet / open Settings. |
| **Ctrl+J** | Open [Conversations](ai.md#manage-conversations). **Ctrl+N** there starts a conversation; return to the editor first for a new query. |
| **Alt+3** | Open [Runs](dbt-runs.md#read-a-run-report). Switching between Runs and Conversations keeps live output and chat drafts. |
| **Esc** in Explorer or chat | Hide that pane and return to the query editor without losing the caret or chat draft. |
| **Ctrl+R** in a function | Save and run the function preview. |
| **Ctrl+D** in the function editor | Delete the selected saved function. Changing the draft name to another function does not select it for deletion. |
| **Esc** in a function (default bindings) | Return to the query and previous Explorer tab, even with suggestions open. The function draft stays. |
| **Ctrl+Q** | Return from function mode; otherwise quit. |

### Complete SQL and change the keys

**Ctrl+Space** opens local SQL completion. By default, **Up/Down** select a suggestion, **Tab** accepts it, and **Enter** inserts a newline. **Esc** in the query editor pauses or resumes IntelliSense without changing the saved setting. **F4** or **Ctrl+Shift+Space** requests [inline AI completion](completion.md#ai-completion).

1. Open **Settings → Keybindings** and select one of the four IntelliSense actions.
2. Press the new shortcut, or choose **Default** to stage the original key. A typing key such as Space can navigate or accept while suggestions are visible and type normally otherwise. The IntelliSense toggle requires a non-typing key.
3. Choose **Save**. Changes apply immediately and survive restarts. A shortcut can be reused in different contexts, but not where the actions overlap. Esc still dismisses inline AI if you rebind the toggle.

## Format SQL

1. Select SQL in a query or function editor, or leave it unselected to format the whole draft. Choose **Format SQL** (**Ctrl+Shift+F**). Undo reverses it in one step.
2. To change the style, open **Settings → Code Formatting**. **Dialect profile** starts on the current dialect; choose PostgreSQL, DuckDB or Cloudflare D1 (SQLite) to edit another. The preview uses sample SQL, not your draft.
3. Choose **Save profile** to apply the style to future formatting. **Reset to defaults** stages a reset; save to keep it. To format after a typing pause, enable **Format as you type** and save. It is off by default, supports undo and never formats just because you opened a draft.

| To change | Look for |
| --- | --- |
| Case, names or indentation | Defaults keep existing case and use four spaces. **Indent size** also controls manual indent and dedent; **Use tab character** affects Tab. **Always use AS for aliases** makes existing aliases explicit without inventing names. |
| Horizontal spacing | **Collapse extra spaces** reduces repeated whitespace between tokens. Choose **One space** under **Around operators** to change `emp=123` to `emp = 123`. Operators, commas and parentheses have separate overrides; **Preserve** keeps their spacing. |
| Line breaks | SELECT lists wrap at five items by default. **Break before predicates** controls `AND` and `OR`. **Wrap JOIN** and **Wrap JOIN conditions** are independent; `ON` and `USING` start on indented lines by default. |
| CASE expressions | **Wrap CASE branches** indents `WHEN … THEN …` and `ELSE` under `CASE` and aligns `END AS` with `CASE`. It does not add an `ELSE`. |

Formatting preserves literals, quoted names, comments and dbt Jinja, including on a plain query page with no project open. It does not render templates, invoke dbt or execute SQL.

## Local run receipts

1. Type `\dreams` and choose **Enable** to collect receipts for *future runs you start* in this workspace and target. It does not import history or chats. Receipts keep keyed identifiers, outcomes and client timings for up to 30 days, not SQL text, rows, profiles or prompts.
2. Open a card to inspect its evidence. A test card means its last two observed executions failed (skips are not passes). A statement card means a recurring statement shape accounted for at least 20% of captured client time. That time can include previews: it is not server-wide workload or proof an index would help.
3. Choose **Dismiss card** to hide the observation or **Forget receipts** to delete its evidence. Disabling collection purges receipts for this scope.

**Explain this card** previews what would be shared. Only **Send reviewed evidence** contacts your AI provider. The inbox does not run SQL or dbt or change your project.

## Local state

DataPug stores local state in `~/.datapug` unless you set `DATAPUG_DATA_DIR`. Startup does not import files or credentials from an older application.

Remembered PostgreSQL passwords, D1 tokens and AI keys and headers use the native OS keyring. PostgreSQL connections opened from a dbt output refer back to that profile instead of saving a password. [Managed profiles](dbt-projects.md#create-a-profile-from-postgresql) contain public routing fields and password environment variable names. **The data directory and its backups are sensitive plaintext**: they can contain preferences, cached catalog names, types, documentation, enum labels, drafts, functions, history and chats. [Reporting a bug](../CONTRIBUTING.md#reporting-a-bug) explains what you can share safely.

`dbt-runs.json` stores bounded display history for each source workspace and project. It retains up to 30 runs per scope (120 overall), with up to 128 node rows and 32 classified messages per run and a 2,048-node limit across the journal. It does not store executable commands, model SQL, returned data, or private variable overrides.

Separate sessions can save different pages in one workspace. If both edit the same draft, look in **Pages** for a recovered copy. It is a separate page, not another link that can overwrite a dbt file. Invalid files or conflicting settings or credential saves block unsafe writes.
