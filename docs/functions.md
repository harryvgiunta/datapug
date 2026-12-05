# Reuse SQL with saved functions

Save a query once for the current source, call it from `FROM` or `JOIN`, or install ready-made checks for common data-quality questions.

[User guide](../GUIDE.md) · [Run and inspect SQL](sql.md)

## Create a function

A saved function is a **local query template**, not a routine installed in the database. For example, make a template that returns one column of your choice from any table:

1. Open `\fn` (or `\functions`). Choose **New**, or **Use current query page as function** to start with a copy of your SQL.
2. Enter the name `column_values`, a description, and the ordered parameters `source:relation, field:identifier`. Use plain names here, without `@` or defaults.
3. Enter `SELECT @field FROM @source` as the body. It must be one `SELECT`, `WITH`, `VALUES` or `TABLE` query. Choose **Save** to store it for this source without executing it.
4. To try it against your own table, choose **Run preview**. For a table `orders` with an `id` column, enter only `orders, id` in **Arguments**, not a function call or a whole statement. Preview **saves and executes** the call but adds no query history.

| Parameter declaration | Use it for | Example argument |
| --- | --- | --- |
| `minimum` | An expression, referenced as `@minimum` | `10` or `1 + 9` |
| `source:relation` | A table name, optionally schema-qualified | `sales.orders` |
| `field:identifier` | One schema, table or column name | `id` or `"Order ID"` |

Keep `@parameters` unquoted in the body. Typed arguments must be SQL names, not strings or arbitrary SQL; expansion quotes the names. To build `@schema.@table`, declare both as `identifier`. Plain expression arguments are parenthesized.

## Insert a saved call

1. Put the caret at the start of a statement or in `FROM`/`JOIN`, then open `\fn`. Type part of the name, signature or description. **Down** enters the list; **Up** from its first row returns to the search without clearing it.
2. Press **Enter** on a function. At the start of a statement this inserts `SELECT * FROM name();`, reusing an existing semicolon. In `FROM`/`JOIN`, it inserts just `name()`. If arguments are required, the caret lands inside the parentheses.
3. Fill in the arguments. For the example above: `SELECT * FROM column_values(orders, id);`. Press **Ctrl+K** to inspect the expanded SQL without connecting, then **Run** when ready.

The picker does not insert a relation into a scalar expression or an argument. If you move the target caret, edit or reload the target document, or change page, function draft or source, reopen the picker. Reconnecting to the same saved source does not lose the insertion point.

To revise a definition, choose **Edit selected** in Functions. **AI Apply** changes only the form draft; choose **Save** to keep it.

### Where a call can run

PostgreSQL and DuckDB expand calls to lateral subqueries, preserving explicit aliases. D1 uses ordinary derived tables: a D1 call cannot use correlated arguments that reference an outer relation.

Schema-qualified native routine calls pass through unchanged. Local calls do not support `WITH ORDINALITY`. Recursive expansion, wrong argument counts or kinds, untyped names in identifier positions and excessive expansion are refused. No substitutions occur in strings, quoted identifiers, comments or dollar-quoted bodies.

Use database parameter binding for untrusted application input. These templates are not a substitute for bound parameters and do not change native PostgreSQL `CREATE FUNCTION`.

## Insert a function name in AI chat

1. Type `\fn` in the chat draft, filter by name, press **Down** and then **Enter**. Only the command is replaced by `name()`; the caret goes inside if the function needs arguments.
2. If the command was pasted or restored, use **Enter** or **Ctrl+Enter** to open the picker instead of sending. To cancel, press **Esc**; focus returns to the query editor and the chat draft stays intact.

Choosing a function only edits the local chat draft. It does not send a [provider request](ai.md), change either editor, execute SQL or save a function.

## Data-quality library

1. In `\fn`, choose **Install quality templates** for the active source. This stores `dq_` templates locally; it never runs SQL or installs server routines.
2. Find a check in the picker and supply its arguments. For example, `SELECT * FROM dq_missing_percent(orders, id);` asks what percentage of `orders.id` is `NULL`. Use identifiers for the relation and field, not quoted string literals.
3. Inspect with **Ctrl+K**, then explicitly **Run**. Like other templates, checks belong in `FROM` or `JOIN`, not in a bare call or scalar expression.

| Question | Available checks |
| --- | --- |
| How many rows or values? | Row counts and deltas; missing or present values; distinct values, excess duplicates and singletons. |
| Are the values valid? | Predicate checks, min/max/sum/average, range and string-length checks, blanks, and `LIKE` patterns. PostgreSQL and DuckDB also have native regex, variance and standard deviation (sample and population). |
| Do the tables agree? | Single-column foreign-key checks, newest timestamp age in seconds, and visible column/schema metadata. |

Metrics return a `value` column; `dq_schema_columns` returns names, types and positions instead. Empty percentage denominators return `NULL`. Duplicate metrics exclude `NULL`; blank strings are not missing values. Timestamps, types, regex and `LIKE` use the selected engine's rules. Metadata checks take schema/table names as **strings** and cannot distinguish a missing table from one the role cannot see.

**Updating the library:** Installing identical definitions changes nothing. A conflicting name cancels the whole installation without overwriting anything. To pick up revised templates (including D1 schema and freshness checks), review the conflicts, rename definitions you want to keep or remove the old copies, then install again.

Checks run in PostgreSQL, D1 SQLite or your local DuckDB engine; DataPug does not fetch the dataset into Python. The library draws on [Soda's check categories](https://github.com/sodadata/soda-core), but does not require Soda, execute Soda contracts or detect anomalies.
