# DataPug roadmap

## Vibe mode — planned

Give DataPug a project goal and a dbt scope. The AI chooses which tools to use, DataPug runs the checks, and the OMP judge decides whether the evidence satisfies the original goal. A green build alone is not enough.

### 1. Start a scoped OMP goal

- Let the user choose a [dbt selector](docs/dbt-runs.md#run-a-selection) or the entire project, review the target, and describe the desired outcome.
- Turn the request into one OMP goal with explicit acceptance criteria. Capture the starting project diff and run an approved `dbt build` for that scope to establish a baseline. For test-only repairs, start with `dbt test` instead.

### 2. Feed each result back into the same goal

```mermaid
flowchart TD
    A[Baseline results] --> B[AI reviews the evidence]
    B -->|Work remains| C[AI proposes a focused change]
    C --> D[DataPug runs approved checks on the change]
    D -->|Node results and diagnostics| B
    B -->|Ready for review| E{OMP judge}
    E -->|Unmet criterion and next step| B
    E -->|Verified| F[Complete]
    E -->|Cannot proceed| G[Blocked]
```

Let the AI inspect sources, lineage, model SQL, test definitions and run history. It can create models and tests, repair an upstream model, correct a faulty test or request more evidence. Keep [data and execution permissions](docs/ai.md#choose-what-chat-may-share-and-check) in force. Allow bounded, read-only inspection of samples and failing rows only with permission.

Reuse staged edits and **AI Review**. Verify the exact revision being judged, not an earlier saved copy. Ask before expanding the scope or changing targets.

### 3. Verify completion and stop safely

Have the OMP judge cite the diff and latest run evidence for each criterion. Require all relevant checks to pass on the final scope. Skipped checks, stale results and weakened tests cannot establish success.

Stop on cancellation, exhausted time or token limits, or repeated attempts without progress. Keep the changes available for review and explain what remains unresolved.

### 4. Make every goal auditable

Give the user and AI a per-goal report with a breakdown by attempt. Reuse DataPug’s change tracking, **Runs** and **AI Usage** rather than counting edits from chat messages.

- **Changes:** Files, models and tests added, modified or removed; lines added and deleted. Separate proposed, applied and reverted edits. Compare the final diff with the starting baseline so retries do not inflate net changes.
- **Results:** Commands, scope, elapsed time, tests passed, failed or skipped, failures fixed or introduced, and the judge’s verdict with supporting evidence.
- **Spend:** Input and output tokens across all attempts, including judge calls, plus estimated cost when pricing is available. Mark missing usage as unknown, not zero.

### Release scenarios

- **Whole project:** “Build a daily revenue model from orders.” Even if the baseline passes, require the new model, tests for one row per day and a successful build that includes them.
- **Selector `tag:billing`:** “Fix the failing billing tests.” Reproduce the failure, repair the cause and rerun the selection. If the test exposes genuinely bad source data, report the blocker rather than relaxing the assertion.
