# DataPug roadmap

## Vibe mode — planned

Choose a [dbt selector](docs/dbt-runs.md#run-a-selection) or the whole project, review the target and describe the outcome. For example: “Fix the failing billing tests without weakening any assertions.” DataPug should keep working toward that goal until the evidence supports it, the user stops it or it needs help.

### Design decision: DataPug owns the goal, OMP chooses the work

Keep one OMP working session per goal. Let it use DataPug’s existing tools and dbt skills to inspect sources, author models, add tests or repair failures. DataPug controls permissions, runs dbt and records the results. A separate OMP reviewer judges whether the changes meet the original requirements. **A passing build is necessary for a build goal, but it does not prove the requested feature exists.**

This differs from OMP’s [interactive `/vibe` mode](https://github.com/can1357/oh-my-pi/blob/main/docs/vibe-mode.md), which directs multiple workers. OMP’s [native RPC goal controller](https://github.com/can1357/oh-my-pi/blob/v19.4.4/packages/coding-agent/src/modes/rpc/rpc-goal.ts#L232-L242) rejects goal creation in the restricted `--no-tools` sessions DataPug uses. Preserve that isolation and manage continuation in DataPug rather than granting OMP direct shell or file access.

```mermaid
flowchart TD
    A[Approved baseline build or test] --> B[OMP inspects evidence and stages changes]
    B --> C[DataPug checks the staged revision]
    C -->|Failed checks and diagnostics| B
    C -->|Required checks passed| D{Independent OMP review}
    D -->|Unmet criterion and next step| B
    D -->|All criteria verified| E[Final diff and report for user review]
    B -->|Needs permission or clarification| F[Pause and ask the user]
    F -->|Resolved| B
    D -->|Cannot verify| G[Report blocker and retain drafts]
```

### Delivery plan

#### 1. Validate staged changes before Apply

**First milestone:** demonstrate that a failing model passes with the proposed fix while the saved project still contains the original version. Chat currently runs dbt against saved files, so simply repeating a build would test the wrong revision.

- Create a disposable project copy from the approved inputs and staged changes. Include required packages and authorized seeds, with separate logs and artifacts. Report missing inputs rather than silently omitting them.
- Use the configured **Isolated validation target** with restricted warehouse permissions. A temporary directory alone cannot contain writes from models, macros or hooks. Never fall back to a live target without approval.
- Tie each result to the exact project revision, resolved target, selected nodes and dbt invocation. Invalidate verification when those inputs change. Keep publication separate through **AI Review** and **Apply**.

#### 2. Continue one goal across attempts

Record the original request, acceptance criteria, approved scope, target and starting diff independently of the chat transcript. Run an approved `dbt build` for the baseline, or `dbt test` for test-only repairs against existing models. If a model changes, [rebuild it before testing](https://docs.getdbt.com/reference/commands/test).

Let OMP request validation after a coherent set of edits, not after every file write. Return structured node results and diagnostics to the same session. Wait for [session settlement](https://github.com/can1357/oh-my-pi/blob/main/docs/rpc.md#yield-vs-settled) before starting another turn or independent review. Ask before widening the selection or changing targets.

#### 3. Give the agent access to evidence

Let OMP inspect lineage, source schemas, test definitions, previous attempts and the cumulative diff. Extend [failed-test investigation](docs/investigate-tests.md) to support bounded, read-only inspection of permitted samples, failing keys and before/after counts. For example, compare an order key before and after a payments join to locate duplicate rows.

Respect [data-sharing and execution permissions](docs/ai.md#choose-what-chat-may-share-and-check) on every read. Identify which connection supplied each observation. A sample from the native connection cannot prove a result on a different dbt target.

#### 4. Require two independent checks for completion

1. **DataPug verifies execution.** Compare the required nodes with the complete [dbt run results](https://docs.getdbt.com/reference/artifacts/run-results-json), not the first 200 nodes shown to chat. Reject stale, empty or incomplete evidence. Flag removed, disabled or weakened assertions for review. A skipped required test is not a pass.
2. **OMP reviews the outcome.** Give a fresh, restricted session the goal, criteria, diff and verified evidence, without editing or execution access. Require a verdict for each criterion with evidence references, unmet requirements and a next action. This uses the [OMP judge approach](https://github.com/can1357/oh-my-pi/blob/main/docs/tools/eval.md#judge-and-judgment-batches), not an assumed `judge()` RPC command. The reviewer cannot override failed checks.

#### 5. Report changes, results and spend

Make the same per-goal report available to the user and the agent, with a breakdown by attempt. Reuse change tracking, **Runs** and **AI Usage**.

- **Changes:** Count files, models and tests added, modified or removed, plus lines added and deleted. Count logical resources from dbt metadata. Separate proposed, applied and reverted changes. Calculate net changes from the starting baseline so retries do not inflate totals.
- **Results:** Show commands, scope, elapsed time, tests passed, failed or skipped, failures fixed or introduced, and review verdicts with supporting evidence.
- **Spend:** Count provider-reported input and output tokens once per request, including retries and reviewer calls. Estimate cost when pricing is available. Label missing usage as unknown, not zero.

#### 6. Add workspace controls and recovery

Show the current goal, progress, latest run and pending diff alongside **Pause**, **Resume**, **Cancel** and **Review**. Stop on cancellation, exhausted time or token limits, or repeated attempts without progress. Explain unresolved failures and retain staged work. After a restart, restore the report and drafts without resuming AI or dbt until the user explicitly requests it.

### Release scenarios

- **Repair `tag:billing`:** Reproduce the failure, repair its cause and rerun the selection. If the test correctly identifies bad source data, report the blocker without relaxing the assertion.
- **Build a daily revenue model:** Start with a passing project. Require a new model, tests for one row per day and a successful build that includes them. If the goal excludes refunds, the reviewer must reject a model that still counts them.
- **Build an analytics layer:** Inspect orders, customers and payments. Create staging models and marts with relationship tests and documentation, then verify the whole project and present the net diff for review.
