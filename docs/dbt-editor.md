# Get feedback in the dbt editor

[User guide](../GUIDE.md)

Find a source, check what a column means, or jump to a warning without running the model. For a path through several models, use the [lineage walkthrough](lineage.md).

## Complete a reference or join

Type in the model editor or press **Ctrl+Space**. Choose a suggestion with the arrow keys and press **Tab** (the default accept key).

| Where you are typing | What to try |
| --- | --- |
| `ref()` or `source()` | Type part of a name. In `source()`, the first argument lists source groups; the second lists tables from that group. |
| An empty `LEFT JOIN` | Choose an indexed model or source before typing `{{`. DataPug inserts the call, finishes its closing braces, and supplies an alias if needed. |
| After a joined alias | Choose `ON`. Suggestions prefer declared foreign keys, then matching names. A match on type alone is a candidate, not a verified relationship. |
| At the start of `ON` | The alias from the current `JOIN` is first. Accept it to insert `alias.` and see only its columns, or type a column prefix to prefer matches from that input. |
| After choosing a join column | A column on the other side with the same name and known type ranks first. If several match, the original `FROM` input wins, followed by earlier joins in query order. Type another alias and a dot to choose from that input instead. |
| Inside Jinja | Type a macro name, `{{var`, or part of a name inside `var('…')`. Variable suggestions show names and paths, never values. |

An existing alias, variable default, or Jinja filter is preserved. PostgreSQL and DuckDB join suggestions can include a cast for text/integer keys. Suggestions use the local project index and cached catalog, not a warehouse query.

If a join has no column suggestions, press **Ctrl+Space** at the qualifier. Check that it matches the alias in `FROM` or `JOIN`, then check the upstream model, its declared columns or the cached schema. A missing model does not supply guessed columns. Use **Problems** for project index notes and offline-check limits.

## Inspect a field or a source

- **F9** or hover shows known columns and types. Scroll inside a wide relation's preview to inspect fields; the preview notes when it reaches 512 fields.
- **F12**, **Ctrl+click**, or the preview's linked heading opens a known definition: model SQL, source YAML, a local subquery, or a table in **Schema**. An unresolved reference has no guessed destination.
- **Shift+F9** on `*` replaces it in the draft only when every output column is known. A partial YAML column list is not enough.
- **Shift+F12** (`\dbt-references`) finds resolved uses of a model, source, macro, `doc()` block, or column. **Enter** opens the selected use.

## Declare a missing source

1. In a dbt SQL file, hover or press **F9** on an undeclared literal `source()` call or a known physical table with no dbt source.
2. Choose **Add missing source** (**Alt+Enter**). An existing group gets the table in its own YAML file.
3. For a new group, use **Settings → Workspace Settings → Default sources YAML** to choose the file. The default is `sources.yml` under the first model directory. DataPug can create that file; it does not change the SQL.

## Jump to a problem

1. Open `\problems`. The count includes navigable issues, not clean files. Use **↑** and **↓** to move **›** without leaving the list. Click a finding or press **Enter** to open the affected text, or the file if no position was reported. **P** and **N** jump between issues. **S** switches between the current file and explicitly checked project files when a project is available.
2. For an extra closing parenthesis, compare **−** (current text) and **+** (proposed text) for the marked issue. Click **Remove extra )** or press **F** with the list focused to delete just that character and return to the draft. This local edit runs no SQL and needs no AI provider. **Ctrl+Z** undoes it. If the draft changes, even after undo, wait for a fresh check before editing again.
3. **Ask AI** (**Shift+F** with the list focused) uses your configured provider. Review the proposed repair and choose **Apply** as in chat, unless you enabled automatic apply. **Advice only** means the provider can explain a skipped check, project-wide limitation or read-only diagnostic, not edit the file. Clean summaries have neither action.

For a skipped check, read the reason in the list. A stale result needs a fresh check before you can act on it. **Enter** opens recovery options when the reported location can no longer be verified. **Problems** in **Lineage** also opens file diagnostics and project index notes.

The editor checks known columns, types, function arguments, joins, and grouping. PostgreSQL and DuckDB flag ungrouped fields; D1 can warn that SQLite may pick a value from any row in the group. Missing type information isn't a mismatch.

Long issue lists are paged. An empty list means no issue was found in the text and files checked, not that the whole project or warehouse passed validation.
