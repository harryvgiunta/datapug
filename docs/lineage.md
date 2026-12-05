# Trace a dbt model or column

[User guide](../GUIDE.md)

Use **Lineage** to answer two questions: *Where does this come from?* and *What else uses it?* You can trace a project without building a model or reading database rows.

## Follow a model

1. Open your dbt project with `datapug .`. In **dbt → Files**, open a model's `.sql` file.
2. Choose **dbt → Lineage**, or use `\dbt-lineage` in the editor. The open file is at the top of the tree.
3. Expand **Upstream** to find what the model reads. Expand **Downstream** to find models, tests, or other project resources that depend on it.
4. Expand another level to follow an indirect dependency. Select a local resource and press **Enter** to open its file.

**Try it in the [Pagila example](examples.md#sqlite-dbt-example):** Open `models/stg_film.sql`. This is one path through its tree; the arrows point from input to consumer.

```mermaid
flowchart TD
    accTitle: A dependency path through Pagila
    source["raw_input.records (film table)"] --> staging["stg_film"]
    staging --> summary["pagila_analytics_row_count"]
    summary --> check["valid_row_count test"]
```

To find out why the count changes when `stg_film` changes, open `pagila_analytics_row_count` under **Downstream**. Its SQL counts the rows returned by `ref('stg_film')`.

## Follow one column

**Column graph** puts the selected field between its inputs above and its consumers below. Try it in your own copy of Pagila:

1. [Create a model](dbt-files.md#open-or-create-a-model) named `film_totals`. Give it this SQL. You don't need to build it:

   ```sql
   select s.row_count as film_count
   from {{ ref('pagila_analytics_row_count') }} as s
   ```

2. In **dbt → Lineage**, expand **Column graph** under `film_totals` and press **Enter** on `film_count`. Above the selected field (`▼`), you'll see `row_count` from `pagila_analytics_row_count`. The alias changes the name, not the value.
3. Press **Up** to highlight `row_count`, then **Enter** to follow it. `film_count` now appears below it as a consumer. Use **Up/Down** to select another node, **O** to open its authored file, and **Backspace** to retrace your steps to the resource tree.

**At the keyboard:** Select `s.row_count` in the editor and press **F9** to inspect the field. Select just `s` to inspect the relation. On an output name, **Shift+F12** lists known uses; **Enter** opens the selected use.

## Read a partial tree

| What you see | What it means |
| --- | --- |
| **No lineage for the open file** | Open an indexed dbt resource, such as a SQL model under **dbt → Files**. |
| **No indexed consumers** | No use was found in this project index. Other projects or dynamic references can still use the model. |
| **No traced inputs** or **No traced consumers** | No column edge is known in that direction. For instance, `count(*)` counts rows, not values from a particular column. |
| **Column trace limited to nearby evidence** or **Lineage display truncated** | Open the next model in the path to inspect it directly. |

The tree uses project files and current drafts. A matching `manifest.json` can add package information. Unknown types stay unknown.

Files changed outside DataPug? **dbt → Files → Refresh** rereads files and, when connected, refreshes the catalog. It does not run dbt or your draft.

## Review the impact of a change

1. Open the model you are changing and use `\dbt-impact`.
2. Pick a local baseline `manifest.json` and choose **Compare metadata**. Compare the draft's outputs and declared columns with the baseline, then review the downstream resources and tests listed for each.
3. Check **Coverage** before deciding what to test. Missing metadata is not evidence that a change is safe.

This comparison does not read rows. **Authorize both reads** is a separate PostgreSQL action: it scans two verified, already-built relations using a common, unique, non-null key. Its counts describe the current tables, not an unbuilt draft or a historical snapshot.

Need to find where a particular row was lost or duplicated? [Investigate a failed data test](investigate-tests.md). For a warning on the open file, [jump to the problem](dbt-editor.md#jump-to-a-problem).
