# Investigate a failed data test

[User guide](../GUIDE.md) · [Watch a worked investigation](../assets/investigate-order-grain.gif)

Use this workflow when a dbt test fails and you need to find where a particular key was duplicated or lost. To see dependencies without reading rows, use [Lineage](lineage.md) instead.

## Find a failing key

1. Open **Runs** (**Alt+3**), select a build or test from the current session, highlight a failing **local data test**, and choose **Investigate**. For navigation alone, **Ctrl+click** the test row.
2. Check the displayed target. The native PostgreSQL connection must match the host, port, database, user, and schema recorded for the run.
3. Choose how to get the rows, then select a cell containing the key you want to follow.

| Choose | What you get |
| --- | --- |
| **Stored rows** | The current contents of a verified failure table, if one exists. This does not enable `store_failures`. |
| **Fresh recheck** | Rows from the supported compiled test `SELECT`, run against current data. It does not reapply test thresholds or recreate the original failure. |

If a read is unavailable, check the target and the run artifacts. Changed routing, an unresolved profile, stale files, or unsupported SQL can prevent DataPug from verifying the read.

## Compare two stages

1. Choose a compiled dependency and a top-level CTE (a named step in the query). Enter the **grain column**: the column you expect to identify one row, such as `order_id`.
2. Choose **Capture before**. With the same key selected, switch to another CTE or **Model output** and choose **Capture after**.
3. Compare the matches. For example, one match before a join and two after means that join's output contains the key twice. Each read keeps at most 25 rows; a capped comparison is marked inexact.
4. Choose **Copy summary** to share the invocation, target, and counts without the cell value, SQL, or variables. After editing the model, rebuild and rerun the test on the intended target.

## Turn a verified failure into a regression test

Choose **Explain / regression**, pick a matching model, and review the evidence before **Send reviewed evidence** sends it to your AI provider. Review the proposed synthetic inputs, expected rows, and YAML diff.

**Apply fixture** writes the file. It does not run the test. Use the [dbt run guide](dbt-runs.md) to review the target and run it; a successful compile alone does not verify the fix.
