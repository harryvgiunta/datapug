# Run and inspect native SQL

Run the part of a draft you intend, page or export its results, and inspect a PostgreSQL plan or definition without running the displayed SQL.

[User guide](../GUIDE.md) · [Workspace and shortcuts](workspace.md)

## Run a query

1. Click the database name and choose the source. It sets the dialect: PostgreSQL, SQLite for [Cloudflare D1](#cloudflare-d1), or DuckDB for a local Parquet file.
2. Write SQL. To run only part of the draft, select it; otherwise the whole draft runs. Statements run in document order and stop at the first failure.
3. Choose **RUN SQL**, press **Ctrl+Enter** in the editor or use `\run` to execute the selected SQL or Jinja, or the whole draft when nothing is selected. Hover over or focus **RUN SQL** for the destination, transaction details and shortcut. The button does not turn a write into a read.

While a query runs, look for the orbit on **Run** and the submitting page tab. The ripple beside **Output** means the displayed rows are still the previous result. The footer shows elapsed time, including time spent waiting for cancellation. With motion disabled, the running state and clock are still visible.

During a native query you can switch to another saved page on the same connection. The running tab stays visible even if it wasn't pinned. Results belong to the connection: they update when the query finishes without taking you away from the page you're editing. A second query or a connection switch still has to wait.

In a project-only SQLite workspace, these query commands preview SQL on the dbt target without building a model or running tests. A README or other non-SQL file is not executed. Queries run in the editor without opening a dialog, and rows appear in **Results**. In chat, **Ctrl+Enter** sends the message; in the function editor it previews the function.

**Ctrl+Shift+Enter** runs the selected toolbar action, not necessarily **RUN SQL**. Select the dbt run, build, test or compile mode you want first. The runner shortcut is listed in **Settings → Keybindings**. **F5** runs the selected toolbar action in project-only SQLite workspaces; on a native source it still runs SQL, and in the function editor it previews the function. **Ctrl+Enter** never confirms a dbt command. After a query fails, correct the draft and submit it again directly from the editor.

| To run something more specific | What to do |
| --- | --- |
| One statement in a long draft | Place the caret inside it and choose **Statement** when visible, or use **Actions → Run native statement at caret** (`\run-statement`). Switch out of authored Jinja first. |
| One read-only statement, with paging required | Press **Shift+F5**. A rejected paged read is never retried as a native run. |
| Explicit native execution, for example a side-effecting function | Press **Ctrl+Shift+F5**. Do not rely on a preview row limit to contain side effects. |
| A top-level CTE, without the final statement | Select its name, declaration, whole body, or several consecutive declarations. Press **Ctrl+Enter** to read the **last selected CTE** and only its dependencies. |

A CTE preview leaves the draft alone. You can include the list comma in the highlight, even if the model ends there. In a dbt draft, Run resolves project variables and Jinja before choosing the CTE’s dependencies. It won’t run the final statement or a dependency that writes. If a project macro needs dbt itself, use **Preview CTE** and confirm the compile. To trace a column’s origin, see [Lineage](lineage.md).

**Ctrl+K** previews SQL after expanding [saved functions](functions.md), without connecting or executing. It checks template expansion and statement boundaries, not database grammar, names or types. A semicolon inside a string, comment, routine body (`$$…$$` or `BEGIN ATOMIC`) or SQLite trigger body does not split the script.

Place the caret on or immediately after a parenthesis, or select that single character, to highlight its matching pair. Nested pairs are matched across lines; parentheses inside SQL strings, quoted identifiers and comments are ignored.

## Protect writes and handle interruptions

**A page size limits displayed rows, not changed rows.** Writes, including modifying CTEs and `RETURNING`, and locking statements run once, natively. PostgreSQL finishes a native read even if a view changes rows beyond the preview.

| Source | What to expect |
| --- | --- |
| PostgreSQL | Native writes, DDL, temporary tables and server routines are available. Standalone table writes autocommit. |
| Local Parquet | DuckDB never changes the selected file. In-memory tables, writes and transactions work; external writes, attachments, extension loading and settings that bypass these restrictions are disabled. The memory budget is 512 MiB, without disk spill. |
| D1 | Each statement is a separate HTTP request. There is no session transaction to roll back across requests. |

**Group PostgreSQL or DuckDB changes:** Run `BEGIN` before the writes, then `COMMIT` to publish them together or `ROLLBACK` to discard them. You can finish the transaction in a later Run on the same connection. Reads inside your transaction are not pageable, and rollback cannot undo an earlier commit.

**Stop a batch:** Choose **Cancel** while the query is running or press **F8**. DataPug requests an interrupt and stops the remaining statements. Wait for the driver to finish. Cancellation does not undo commits or guarantee a remote rollback on D1.

**Recover a PostgreSQL connection:** If an idle connection has expired *before* SQL is sent, Run reconnects to the saved target and submits the captured SQL once. It does not resume a lost transaction. If the connection breaks *after* submission, **check the outcome before retrying**; DataPug does not replay the SQL.

## Find a query error

1. Open the failed result tab (selected automatically after **Run SQL**). It gives the statement number, reason, and a correction when known.
2. Choose **Jump to error** or press **Shift+F8** to jump to the marked token or insertion point. Without a reliable position, DataPug identifies the statement's lines rather than guessing a column.
3. Edit the draft to clear the marker. Locations in generated SQL are labeled; an error in a copied CTE definition points back to its original token.

The footer's **Char**, line and column positions start at 1. Tabs and line endings are escaped; `EOF` means just past the final character. For PostgreSQL, DataPug retains a validated SQLSTATE; status messages omit raw driver text, server DETAIL/HINT and SQL literals.

## Page, find and export rows

**Run SQL** pages reads by default, including reads within scripts. **Settings → General → Default rows returned** starts at 50 per page; the ceiling is 10,000 (zero uses that ceiling). Your SQL and history are unchanged. No `COUNT(*)` is added; PostgreSQL fetches a page plus one lookahead row and closes the cursor.

1. In an unpinned read result, choose **Previous** or **Next**. Each page reads only that statement again, without rerunning the script or adding history. Your `LIMIT` and `OFFSET` still apply.
2. For repeatable ordering, use a unique `ORDER BY`. Pages are not a snapshot: concurrent changes can shift rows. A small page does not make a sort, aggregate or deep offset cheap.
3. To find text, focus the grid and press **Ctrl+F**. **F3** and **Shift+F3** move between matching cells in the current buffer; they do not fetch another page.
4. Double-click a cell or press **Enter** to see its whole value inside the grid. Scroll long text or JSON with the mouse wheel or **Page Up/Down**. **Ctrl+C** copies the original value. **Esc** closes the viewer and returns to the cell.

When a Results tab shows an error instead of rows, **Copy** copies the full displayed error. An empty result without an error leaves the clipboard unchanged.

Choose **Export…** or run **\export**. Enter a filename in **Export to**, or choose **Browse…** and **Use folder**. A relative name uses the current working directory. Use `~` for your home folder and **Right** to accept a suggested folder. The format adds its extension if you omit it. Changing the destination, scope, format or headings cancels any pending overwrite confirmation.

**Format** defaults to UTF-8 CSV. Excel writes an `.xlsx` workbook; formula-like text stays literal. **Headings** is on by default. Turn it off to omit the first row of column names in CSV and Excel. Parquet stores names in its schema, so turning headings off uses `column_1`, `column_2` and so on. NULL stays null in Parquet and becomes an empty cell in CSV and Excel.

| To take data out | Choose |
| --- | --- |
| Copy from the displayed grid | Copy one cell for its value alone; multiple cells include column headers and use tabs. Drag the **│** at the right edge of a column header, or press **Alt+Left/Right** to resize the focused column. Copying and exporting keep the full value. |
| Save the entire read | **Full result** is the default whenever available, even with a selection. It reruns the original statement with its `LIMIT`/`OFFSET`. Requires an unpinned pageable result on its original idle connection outside a transaction. |
| Save only the highlighted rectangle | **Selected cells** includes only marked rows and fields. |
| Save captured rows without rerunning SQL | **Selected rows** includes **all columns** of the marked rows. **Buffered page** includes all fetched rows and fields. If a full export is unavailable, the selection or buffered page is the default. |

PostgreSQL and DuckDB fetch full exports in batches. D1 uses separate bounded pages, so changes during export can move rows.

The default deadline is 30 seconds. **Settings → General → Max query timeout** sets 1–3,600 seconds per manually submitted PostgreSQL statement, including result pages and full exports. A shorter server timeout still wins. Manual Explain also has a 30-second ceiling; this setting does not extend AI, background or dbt operations.

## Explain a PostgreSQL query

1. On a live PostgreSQL connection outside a user transaction, select one read-only query or leave it as the whole draft. Choose **Explain** in the Run menu or use `\explain`. Choosing the command starts it; clicking **Explain** again repeats it.
2. In the **Plan** tab, inspect estimated rows, startup/total costs (planner units, not time), filters and join/index conditions. Expand nodes for sort or group keys. **Space** folds a branch; use the arrow keys to navigate or scroll long conditions.
3. To compare estimates, press **P** in the tree to pin the first, explain again on the same source, then press **C**. **Ctrl+C** copies the complete raw JSON, **including literals**.

DataPug uses `EXPLAIN (FORMAT JSON, ANALYZE FALSE)`. The query does not execute, though planning can evaluate immutable functions. Plans over 64,000 characters are withheld, not truncated. Explain leaves row results and Run history alone.

To inspect an *actual* plan captured elsewhere, use `\import-plan` and paste PostgreSQL plan JSON, not SQL. The reported timings and rows come from that unverified capture; import never runs `ANALYZE`.

## PostgreSQL schema catalog

1. In **Explorer → Schema**, expand a relation for columns and indexes, or **Partitions** for its visible children. Index details distinguish ordered key columns from included columns and identify unique, partial, invalid or deferrable indexes.
2. On a live connection, use **Definition** on a table for columns, constraints and partition details, or **View query** for a view or materialized view. Press **Enter** on an index or function/procedure overload to see its definition. Aggregates show signatures only.
3. For fresh metadata, use `\refresh-pg-schema` with an exact schema name, or **Refresh schema** for everything. Neither executes your draft. Unqualified names follow the connection's ordered `search_path`, including temporary tables that shadow other names; qualify a table outside that path.

The catalog also lists sequences, extensions, collations, composite/domain types and routines by schema. The definition viewer is read-only and copyable, not a schema dump. It does not execute definitions, read rows or advance sequences. A cached catalog is not proof the role can still see an object.

For index usage, open `\pg-workload`. **Read counters** reads statistics visible to the role; **Read + estimate** also plans your supplied statement. A reset, a short observation window or missing extension access limits the evidence. Zero scans alone is not a reason to drop an index. The review neither enables extensions nor changes indexes.

## Cloudflare D1

**Connect:** Use an account/database-scoped token: **D1 Read** for reads or **D1 Write** for manual writes. Supply the database UUID to skip name listing. If **Remember** is off, drafts still belong to the D1 workspace; reconnect prompts for a token.

**Write SQLite SQL:** D1 uses Cloudflare's [raw query API](https://developers.cloudflare.com/api/resources/d1/subresources/database/methods/raw/) and [native SQLite statements](https://developers.cloudflare.com/d1/sql-api/sql-statements/), not a local snapshot or fallback. The source header and permitted AI context show the reported SQLite version. Tables, views, generated columns and foreign keys populate the schema cache.

**Know the limits:** Session transactions, temporary objects and attached databases are refused. There are no `LATERAL` joins or server `CREATE FUNCTION`; [local query templates](functions.md) work without correlated arguments. An interrupted write may already have taken effect. Writes are never retried automatically.

D1 has no cursor. For a paged read, DataPug checks the native `EXPLAIN` program and applies an outer `LIMIT`/`OFFSET`. Only an explicit native run bypasses paging for a regular `SELECT`; the API may return the full result. Its 50 MB response and 30-second operation limits still apply.

## Edit or clone a connection

Open the database menu or **Settings → Data source**, then choose the action for the workspace you want. **Test connection** and **Cancel** leave the original untouched.

### Keep this workspace

1. Choose **Edit connection…**, select the workspace, and change its fields. Its pages, history, and local functions stay put.
2. Finish any open transaction, then choose **Save and reconnect**. Saving clears results and closes the old connection. Editing a different workspace doesn't switch to it.

Uncheck **Remember** to remove the stored login and keep the new credential only for this session.

### Start a separate workspace

1. Choose **Clone connection…** and pick a saved connection. Enter the new password or token; secret fields start blank.
2. Choose **Add**. The new workspace opens with a blank page; the original stays unchanged. Cloning Parquet does not copy the file.

Need only the query? Choose **Actions → Copy Page To Workspace…** and pick a destination. Its **Pages** list receives an independent draft with the current SQL, name, description and cursor position. You stay in the original workspace; copying neither connects nor executes SQL nor overwrites a page.
