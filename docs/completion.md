# Get SQL suggestions while typing

Complete table names, columns, joins and predicates from the current source, check an underlined error, or explicitly request an AI edit.

[User guide](../GUIDE.md) · [Workspace and shortcuts](workspace.md)

## Build a query with IntelliSense

1. Start a statement with a table name and accept its suggestion. For example, accepting a PostgreSQL table can insert `SELECT  FROM "hr"."employees" AS e` and leave the caret between `SELECT` and `FROM`. Accept a schema prefix first to insert `schema.` and narrow the choices.
2. Type in the projection to filter its fields. Accept a field, **type a comma yourself**, then start the next field. Already-projected fields are excluded in that scope. Type `e.` to get only that alias's fields.
3. After a table, look for `WHERE` or `JOIN`. After a joined table, look for `ON` or `USING` (except cross or natural joins). Accepting an unfinished keyword puts the caret after its separator and offers the next choices.

Suggestions use the active statement and scope, including nested queries, alias shadowing, CTE output lists, derived tables, [saved function](functions.md) outputs and legal outer references. They work offline and during a running query. Unknown names or types aren't invented; silence between a finished expression and its existing alias or `FROM` can be intentional.

The popup shows the kind, type, source and documentation for a choice. **Alt+Up/Down** scrolls details without moving focus. **Esc** in the query editor pauses suggestions across typing, new lines and page changes. Press it again to resume if IntelliSense is enabled. Backslash commands still work while paused; neither press requests AI.

The arrow and accept keys act on a visible list. If the caret scrolls out of view, those keys return to the editor. A schema refresh updates an open SQL list without reopening one you dismissed; if the highlighted choice changes before acceptance, the old keystroke cannot insert the new choice.

### Choose what gets inserted

Use **Settings → Auto Complete** to change these defaults:

| Setting | What changes |
| --- | --- |
| **Automatically add FROM** | On by default: accepting the first column before writing `FROM` can produce `SELECT e.employee_id FROM hr.employees AS e`. The caret stays in the field list. Turn it off to choose the source yourself. |
| **Automatically add CTE FROM** | Accepting `picked.*` can insert `SELECT p.* FROM picked AS p`. Turn this off to keep CTE suggestions without adding that source. Turning off **Automatically add FROM** disables both automatic insertions. |
| **Qualify columns** | **always** uses the visible alias. **when needed** permits bare fields with one local source; multiple sources, ambiguous names and a qualifier you already typed keep prefixes. |

Accepting a `FROM`/`JOIN` table adds a short alias that does not collide with other names, or preserves one you've written. Explorer insertion respects the same caret scope and schema qualification.

## Complete a join, grouping or function argument

**Join keys:** Declared foreign keys supply predicates in either direction. After typing one side of a key, compatible columns on the other side are suggested, with foreign keys and matching names first. `USING` offers shared columns. A CTE or derived table can supply a key only if its projection exposes every key column from the same input without ambiguity or transformation. Parquet has no foreign-key catalog.

**Grouping:** `GROUP BY` can offer the nonaggregate parts of the projection, including complex expressions and known `*` fields. Already grouped expressions, aliases and ordinals are not repeated. An unresolved star is not treated as a complete list. Casts, window functions, snippets, and `INSERT`/`UPDATE` columns also depend on the caret position.

**Routines:** PostgreSQL and DuckDB show catalog signatures, return types and documentation; D1 uses native SQLite help. For a saved function's `relation` argument, choose a table or CTE without an alias. A later `identifier` argument suggests columns from the preceding relation arguments, not the function output. Unknown inputs do not supply guessed columns.

**PostgreSQL objects:** Look for indexes in index commands, casts for composite/domain types, and collations where applicable. `INSERT … ON CONFLICT` suggests plain key columns of matching valid, non-partial, immediate unique indexes; included columns do not count. These are hints, not server validation. See the [PostgreSQL schema catalog](sql.md#postgresql-schema-catalog) for definitions.

## Find a value for a predicate

After a `WHERE` or `HAVING` operand, IntelliSense suggests operators suitable for its type. `IN` starts a parenthesized list. There are three ways values can appear:

| Source of suggestions | Does it read rows? |
| --- | --- |
| PostgreSQL enum/domain labels, including enum-array elements | No. These come from catalog metadata. |
| A value seen in results | No new read. Samples accumulate for known source columns within memory limits, newest first. Small PostgreSQL array or DuckDB list cells can supply element suggestions. |
| **Select distinct ‹column›…** | **Yes.** This explicitly browses current values from the connected source, even if samples already exist. **Ctrl+Space** can also fetch distinct values on a cache miss; expanding an Explorer column requests distinct values, not a result sample. |

Choose a value to replace only the current literal; undo restores it. Browsing does not run or change the query draft. Typing, moving the caret, switching tabs and restoring a page never fetch values.

With the value cache off, you can still browse without retaining choices. Cached values stay in memory and clear at exit, reconnect, schema refresh, after writes or when value-cache settings change. **Clear cache** also discards pending results. Limits bound stored values, **not database scan cost**.

## Check an underline or inspect a CTE

1. Hover over an underlined token or put the caret there and press **F9**. For example, `SELECT * FROM orders AS o WHERE x.id = 5` marks `x` and tells you which aliases are visible.
2. For a CTE in a native or dbt draft, hover over or select its declared name or a reference to it, or press **F9** there. The popup shows its authored SQL and inferred columns and types. To follow an output back to its inputs, use [Lineage](lineage.md).

Diagnostics run offline and never block **Run**. They can identify ambiguous columns, invalid output positions, known column-count mismatches and insert values that don't match their targets. Possible type mismatches are warnings. The database is authoritative for dynamic SQL, extensions and metadata DataPug doesn't know.

Underlines are wavy in direct kitty, Ghostty and WezTerm sessions and straight in other terminals. Set `DATAPUG_UNDERCURL=1` for another terminal that supports curved underlines, or `=0` to force straight ones.

## Refresh stale suggestions

After the first successful connection, DataPug saves a committed catalog snapshot for that source in `schema_cache.json`. After disconnect or restart, the header, suggestions and permitted AI schema context mark it **cached** with its capture time. Seeing a name does not establish that it's still visible.

Reconnect or use **Schema → Refresh schema** to replace the snapshot, even if the live catalog is now empty. Neither restoring nor refreshing runs your draft. A successful `SELECT *` or `SELECT alias.*` on a known table can also reveal changed columns, even with zero rows: DataPug refreshes metadata without rerunning the query or treating computed fields as table columns.

The snapshot includes catalog names, columns, keys, indexes, partition links, routine signatures and PostgreSQL enum labels. It excludes temporary PostgreSQL objects, uncommitted changes, rows, value samples and credentials. Definition text is fetched on demand, not cached or sent to AI. For local Parquet, only the selected file's `data` schema survives restart, not in-memory tables or macros.

## AI completion

1. Configure your OpenAI-compatible provider in [AI settings and permissions](ai.md). To request a proposal at the caret (in either the SQL editor or the function body editor), press **F4** or **Ctrl+Shift+Space**. There is no automatic key import or hidden provider fallback.
2. To request proposals automatically, opt in to **AI completion while typing** under **Settings → AI: Assistance & Skills**. It waits 750 ms after a real edit, not a caret move, startup or page restore. Local suggestions do not wait for AI, and inline AI completion runs over DataPug's fast stateless utility transport so it stays responsive even while SQL queries are running or an OMP chat turn is active.
3. Inspect the visible preview; use **Alt+Up/Down** to scroll, then the configured accept key (**Tab** by default) to apply an edit. Nothing applies automatically, even with automatic chat edits enabled. Accepting does not run SQL or save a function. Use chat for a larger replacement.

**What leaves the editor:** A bounded window of current SQL and, if allowed, cached schema and signatures. **SQL literals can contain sensitive data.** Inline requests never read the database, call tools, attach separate row values, or send query history or unrelated pages. Disable schema sharing to omit schema context too.

A request can return up to three edits, with a 15-second total deadline and no automatic retry. Editing, moving the caret, switching page or function, changing the source, schema, provider or parameters, pressing Escape, pausing IntelliSense or exiting invalidates pending results. An invisible preview cannot be accepted.
