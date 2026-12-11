# Coming from dbt Cloud

A quick guide for analytics engineers moving from the dbt Cloud IDE to DataPug with PostgreSQL.

[User guide](../GUIDE.md)

## Mental model: dbt Cloud vs DataPug

| In dbt Cloud | In DataPug | What to know |
| --- | --- | --- |
| **Preview** button on a model | **Ctrl+Enter** (**Run SQL**) or **Run → Preview Model** (`\dbt-preview`) | **Ctrl+Enter** renders Jinja and queries your native PostgreSQL connection without building. **Preview Model** runs `dbt show` on your dbt target. Neither materializes tables. |
| **Preview CTE** / highlight SQL | Highlight SQL + **Ctrl+Enter**, or **Preview CTE** (`\dbt-preview-cte`) | Put the caret in a top-level CTE and run `\dbt-preview-cte` to inspect rows at that step. |
| **Build / Run / Test** bottom bar | **Run Model** dropdown, **Runs** (**Alt+3**), or `\dbt-build` / `\dbt-run` / `\dbt-test` | Runs real `dbt` against your private `profiles.yml` target and streams per-node status in **Runs**. |
| **Lineage** tab | **Alt+L** or **dbt → Lineage → Open Graph** | Interactive model + column lineage with multi-select, `dbt ls` execution preview, run/freshness badges, diff overlays, and direct build/test/exposure actions. |
| **Git button** (Commit & Sync, Pull, Branch, Revert, Open PR) | **Alt+G** (or click the branch indicator in the footer) | Stage / **Stage All**, **Unstage All**, **Discard…** (tracked edits), **Commit**, **Fetch**, **Pull (`--ff-only`)**, **Push / Publish**, **Create PR…**, and **PR Checks** (when `gh` or `glab` is installed). |
| **Environment credentials** (configured once in UI) | Two separate pieces: **Native PostgreSQL** (**Ctrl+O**) + private **`profiles.yml`** | Native PostgreSQL powers fast SQL queries, schema browsing, and failure-row inspection (stored in your OS keyring). `dbt build`/`run`/`test` use your private `profiles.yml`. DataPug keeps them separate so keyring secrets are never exported to subprocesses. |
| **Terminal / CLI bar** | **Terminal command…** (`\run-command`) | Stream non-interactive commands in **Runs**, or hand off to an interactive shell in the same terminal window and resume cleanly. |

## First 5 minutes on an existing PostgreSQL dbt project

1. **Open your checkout:** From the repo directory, run `datapug .`. DataPug opens **dbt → Files** immediately without running SQL or dbt.
2. **Connect PostgreSQL for queries & schema browsing:** Press **Ctrl+O**, choose **PostgreSQL**, enter your dev connection details, and check **Remember** to save the password in your OS keyring.
3. **Verify your dbt target:** Open **dbt → Project Home** and click **Check Setup**:
   - Confirm the discovered `profiles.yml` path, target name, and dbt runtime.
   - If your `profiles.yml` uses `{{ env_var('...') }}`, export those variables in your shell **before** launching DataPug (DataPug intentionally does not auto-load `.env` files). **Check Setup** lists any unset variable names.
   - When the dbt target matches your native PostgreSQL connection, DataPug enables verified **Investigate failed test** row/grain tracking and **Model impact** data comparisons.
   - Click **Run dbt debug…** right from Project Home to verify the warehouse connection without building models.
4. **Edit, preview, and build:** Open a model in **dbt → Files**, press **Ctrl+K** to inspect rendered SQL offline, **Ctrl+Enter** to preview results, or **Run Model → Build model and tests** to materialize and test.
5. **Commit and open a PR:** Press **Alt+G** to review diffs, **Stage All**, **Commit**, **Push / Publish**, and click **Create PR…** (install [GitHub CLI (`gh`)](https://cli.github.com/) or [GitLab CLI (`glab`)](https://gitlab.com/gitlab-org/cli) if the PR buttons are disabled).

## Helpful habits to know early

- **Saved files vs drafts:** DataPug autosaves dbt files after a short pause, and Git always stages files on disk. If an editor draft differs from disk (for example, after an external edit), **Alt+G** displays an unsaved-draft warning banner.
- **Diverged branches:** **Pull (`--ff-only`)** never rewrites history or silently merges. If your branch has diverged from upstream, click **Terminal…**—DataPug prefills `git pull --rebase` in the same terminal and reloads your workspace when you return.
- **Find anything fast:** Type `\` in the editor to open the command palette (for example, `\dbt-exposures`, `\dbt-search`, `\dbt-lineage`, `\run-command`).
