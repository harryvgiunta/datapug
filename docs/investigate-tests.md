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

1. Click a key cell or press **Enter** on it. Choose a compiled dependency. Edit **Grain column** to name the model column you expect to identify one row, such as `order_id`. A test can rename it to something like `from_field`. Press **Enter** to focus the stage list without reading.
2. Select a top-level CTE (a named query step) such as `base`, then choose **Read before**. Choose another stage, such as `joined_payments` or **Model output**, and choose **Read after**. Selecting a stage never queries the database. **Cancel read** (**F8**) is available during a read.
3. Compare the matches beside each stage. One before a join and two after suggests inspecting the join and the grain of its inputs. These are independent reads, not proof of causation. Each keeps at most 25 rows; **25+** is inexact. **More…** shows the latest stage rows. Changing key, model or grain resets the comparison.
4. **Copy summary** shares the invocation, target and counts without the cell value, SQL or variables. **Open model** opens verified source at the chosen CTE when the location is unambiguous, otherwise at file level. Use **Alt+3** → **Return to evidence** on that test for the last captured rows and counts in this workspace session. This historical view is read-only, even after editing.

## Verify the saved repair

1. Save the model. In **Runs** on the original failure, choose **Review fresh build…**. Check the target and PostgreSQL route. Re-enter the intended variable overrides; blank uses project defaults. The old command and variables are not replayed.
2. **Preview exact scope** runs `dbt list`. Only the model you opened and the required test may be selected. If the test file changed or the scope cannot be confirmed, stop and review the definition and selection. Do not weaken the test or broaden the build to force a pass.
3. Check the saved revision and choose **Build model and run test** only when ready. This runs project hooks and writes to the target. Check **Runs** for a fresh model success and the required test’s pass on that revision. A skip, a successful compile, or an empty recheck is not a pass. To revisit the old evidence, select the original run and failed test again.

## Turn a verified failure into a regression test

**Ask AI** (**Shift+F** on a failure) sends the selected failure to the displayed provider. **More…** offers the separate action for all failures. These actions don't attach the sampled rows.

For a reviewed handoff, choose **More…** → **Explain / regression** in the investigation, pick a matching model, and review the evidence before **Send reviewed evidence** sends it to your AI provider. Review the proposed synthetic inputs, expected rows, and YAML diff.

**Apply fixture** writes the file. It does not run the test. Use the [dbt run guide](dbt-runs.md) to review the target and run it; a successful compile alone does not verify the fix.
