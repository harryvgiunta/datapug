# Investigate a failed data test

[User guide](../GUIDE.md) · [Watch a worked investigation](../assets/investigate-order-grain.gif)

Use this workflow when a dbt test fails and you need to find where a particular key was duplicated or lost. To see dependencies without reading rows, use [Lineage](lineage.md) instead.

## Find a failing key

1. Open **Runs** (**Alt+3**) and select the failed local data test. Click for the error. **Definition** (**Enter**) opens the verified source. **Executed SQL** (**Ctrl+click**) opens the test query in a tab without running it.
2. Choose **Investigate failing keys**. For saved runs, use **Context / Log…** and explicitly **Revalidate & Investigate Test…** first. Check that the native PostgreSQL connection matches the run's host, port, database, user and schema. Opening the report does not query the database.
3. Choose one of these reads. Use **Change evidence…** to switch later. A successful new read replaces the sample and clears the key and comparisons.

| Choose | What you get |
| --- | --- |
| **Stored rows** | The current contents of a verified failure table, if one exists. This does not enable `store_failures`. |
| **Fresh recheck** | Rows from the supported compiled test `SELECT`, run against current data. It does not reapply test thresholds or recreate the original failure. |

If a read is unavailable, check the target and the run artifacts. Changed routing, an unresolved profile, stale files, or unsupported SQL can prevent DataPug from verifying the read.

## Compare two stages

1. Click a key cell or press **Enter** on it. Choose a compiled dependency. Confirm the **grain column**: the model column you expect to identify one row, such as `order_id`. The test may have renamed it.
2. Select a top-level CTE (a named query step) such as `base`, then choose **Read before**. Choose another stage, such as `joined_payments` or **Model output**, and choose **Read after**. Selecting a stage never queries the database. **Cancel read** (**F8**) is available during a read.
3. Compare the matches. One before a join and two after suggests inspecting the join and the grain of its inputs. These are independent reads, not proof of causation. Each keeps at most 25 rows; **25+** is inexact. Changing key, model or grain resets the comparison.
4. **Copy summary** shares the invocation, target and counts without the cell value, SQL or variables. **Open model** opens verified source at the chosen CTE when the location is unambiguous, otherwise at file level. Use **Alt+3** → **Return to evidence** on that test for the last captured rows and counts in this workspace session. This historical view is read-only, even after editing.
5. Save the model. Review a fresh build on the intended target with the intended variables. Check that the required test actually ran and passed on the repaired revision. A skipped test or successful compile is not a pass.

## Turn a verified failure into a regression test

**Ask AI** (**Shift+F** on a failure) sends the selected failure to the displayed provider. **More…** offers the separate action for all failures. These actions don't attach the sampled rows.

For a reviewed handoff, choose **Explain / regression** in the investigation, pick a matching model, and review the evidence before **Send reviewed evidence** sends it to your AI provider. Review the proposed synthetic inputs, expected rows, and YAML diff.

**Apply fixture** writes the file. It does not run the test. Use the [dbt run guide](dbt-runs.md) to review the target and run it; a successful compile alone does not verify the fix.
