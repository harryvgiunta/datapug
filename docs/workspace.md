# Work with pages, results and keyboard shortcuts

Keep a draft handy, compare results across runs, and find the shortcut for the pane you're using. [User guide](../GUIDE.md)

## Open and pin a page

1. Press **Alt+1** to open Explorer and choose **Pages**, or press **Ctrl+N** in the query editor for a new query. The old draft stays in Pages. Pages, functions, history and conversations belong to the current connection.
2. Select a page. Pages stay in creation order, oldest first, even when filtered. Press **Up** on the first row or in an empty list to focus search; **Down** returns to the list.
3. Choose **Pin Page** (**Alt+P**) below the editor to keep a query or dbt file on the tab strip. Switch pins with **Ctrl+PageUp** and **Ctrl+PageDown**. Each keeps its draft and cursor, including after a restart. **Unpin Page** removes only the tab.

## Keep or close a result

1. Run a batch with **Ctrl+Enter** or **F5**. Each statement gets a tab (**Results 1**, **Results 2**, …) with its row count and timing after a successful run. You can select cells, copy them or export results as CSV.
2. Use **Pin** before running again to keep a result. On **Results 1**, Pin creates a separate snapshot; on another result, it keeps that tab. Look for **◆**. The next run replaces unpinned results.
3. To remove just the selected tab, choose **Close** or press **Ctrl+W**, including on **Results 1**. To hide the whole output *without losing tabs*, click **[x]** or press **Esc** with results focused. Esc clears a grid selection first. Type `\results` in the editor to reopen output.

## Arrange the workspace

In a small terminal such as 80×24, running a query opens full-width output. **Alt+2** switches back to the editor at the same caret; **Alt+1** toggles Explorer as a drawer. With more room, both panes can stay visible and **Alt+2** switches focus.

Drag a vertical divider to resize Explorer or Conversations. Drag **Query results** or the horizontal line beside it to resize output. Click a schema row to browse it; **[x]** closes Explorer and `\schema` reopens it. Hover over a button to see its shortcut.

Backslash commands are editor actions, not SQL clauses. You can use one mid-query: only the command is removed. Text inside SQL strings and comments is left alone.

## Shortcuts by task

### Run and inspect SQL

| Keys | Action |
| --- | --- |
| **Ctrl+K** or **F6** | Preview expanded SQL without executing it. |
| **Ctrl+Enter** or **F5** | Run SQL; reads are paged by default. |
| **Shift+F5** | Run one guarded read-only statement. |
| **Ctrl+Shift+Enter** | Run the native statement at the caret. |
| **Ctrl+Shift+F5** | Request native execution instead of guarded paging. |
| **F8** / **Shift+F8** | Cancel a connection or running query / revisit the latest query error in an unchanged draft. |
| **Ctrl+Right** / **Ctrl+Left** | Fetch the next / previous page in a result grid. |
| **F9** / **F12** | Inspect a field or relation / jump to a known relation definition. |

### Edit, find and fold

| Keys | Action |
| --- | --- |
| **Ctrl+A** | Select the draft in an editor or chat composer. |
| **Alt/Option+Left / Right** | Move by word. |
| **Alt/Option+Up / Down** | Move by page, or scroll completion details when they overflow. |
| **Tab** / **Shift+Tab** | In a snippet, move between fields (**Esc** exits). Otherwise indent / dedent the caret line or selection in the SQL query, even with suggestions open. |
| **Ctrl+F** | Find literal text. **Enter** / **Shift+Enter** move between matches and wrap; **Esc** closes Find. |
| **Shift+F7** / **F7** | Fold or expand the section at the caret / all sections. **F7** expands if any section is folded. |
| **Ctrl+Shift+F** | [Format the selection or whole draft](#format-sql). |

Click once to place the caret, twice to select a word bounded by whitespace (`orders.order_id` stays together), or three times to select the logical line, including indentation but not its newline. Drag to select any range. **Enter** carries indentation to the next line.

Fold arrows beside line numbers also toggle sections. Folding changes only the view: Find reveals hidden matches, and copying or running a selection includes folded lines.

### Move between tools

| Keys | Action |
| --- | --- |
| **Ctrl+O** / **Ctrl+,** | Add PostgreSQL, Cloudflare D1 or local Parquet / open Settings. |
| **Ctrl+J** | Open [Conversations](ai.md#manage-conversations) and focus its tabs. **Ctrl+N** there starts a conversation. |
| **Esc** in Explorer or chat | Hide that pane and return to the query editor without losing the caret or chat draft. |
| **Ctrl+R** in a function | Save and run the function preview. |
| **Ctrl+D** in the function editor | Delete the selected saved function. Changing the draft name to another function does not select it for deletion. |
| **Esc** in a function (default bindings) | Return to the query and previous Explorer tab, even with suggestions open. The function draft stays. |
| **Ctrl+Q** | Return from function mode; otherwise quit. |

### Complete SQL and change the keys

**Ctrl+Space** opens local SQL completion. By default, **Up/Down** select a suggestion, **Enter** accepts it, and **Esc** in the query editor pauses or resumes IntelliSense without changing the saved setting. **F4** or **Ctrl+Shift+Space** requests [inline AI completion](completion.md#ai-completion).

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

Formatting preserves literal text, quoted names, comment contents and the spelling of dbt Jinja expressions. It does not render templates, invoke dbt or execute SQL.

## Local run receipts

1. Type `\dreams` and choose **Enable** to collect receipts for *future runs you start* in this workspace and target. It does not import history or chats. Receipts keep keyed identifiers, outcomes and client timings for up to 30 days, not SQL text, rows, profiles or prompts.
2. Open a card to inspect its evidence. A test card means its last two observed executions failed (skips are not passes). A statement card means a recurring statement shape accounted for at least 20% of captured client time. That time can include previews: it is not server-wide workload or proof an index would help.
3. Choose **Dismiss card** to hide the observation or **Forget receipts** to delete its evidence. Disabling collection purges receipts for this scope.

**Explain this card** previews what would be shared. Only **Send reviewed evidence** contacts your AI provider. The inbox does not run SQL or dbt or change your project.

## Local state

DataPug stores local state in `~/.datapug` unless you set `DATAPUG_DATA_DIR`. Startup does not import files or credentials from an older application.

PostgreSQL passwords, D1 tokens and remembered AI keys and headers use the native OS keyring; JSON stores only credential references. **The data directory and its backups are sensitive plaintext**: they can contain preferences, cached catalog names, types, documentation, enum labels, drafts, functions, history and chats. [Reporting a bug](../CONTRIBUTING.md#reporting-a-bug) explains what you can share safely.

Separate sessions can save different pages in one workspace. If both edit the same draft, look in **Pages** for a recovered copy. It is a separate page, not another link that can overwrite a dbt file. Invalid files or conflicting settings or credential saves block unsafe writes.
