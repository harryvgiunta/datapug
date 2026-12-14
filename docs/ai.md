# Use the AI assistant and control what it shares

Connect an optional OpenAI-compatible provider, author SQL and dbt changes in an isolated staging overlay, and control what DataPug may share, check or execute. For suggestions as you type, see [AI completion](completion.md#ai-completion). [User guide](../GUIDE.md)

## Settings organization

AI controls are grouped into five focused sections under **Settings**:

| Settings section | What it controls |
| --- | --- |
| **AI: Providers & Models** | Provider profiles (base URL, model ID, **Populate models**, unified **Effort**, max output tokens, streaming usage opt-in, API key and custom headers in the OS keyring). |
| **AI: Runtime & Sandbox** | Optional OMP binary location and **Check runtime**, workspace **Execution mode** (`Confined overlay` / `Container sandbox` / `Trusted host`), container backend status, resource/timeout limits, **Recreate sandbox**, and task active-elapsed ceiling. |
| **AI: Data & Execution Permissions** | Schema metadata sharing, per-workspace query history, sample data and sample-row cap, SQL validation (`EXPLAIN` / read-only execution), isolated validation target, additional project roots, and **Post AI Code Assistance Hooks** (requiring explicit dbt hook authorization). |
| **AI: Assistance & Skills** | Inline AI completion while typing, auto-apply for eligible visible edits, auto-document new pages, and bundled **Skills** preview. |
| **AI: Usage** | Locally saved workspace totals across **Chat**, **Completion**, and **Utilities** (including Page details, Document Project, Evidence, and Dreams). |

## Connect a provider

1. Open **Settings → AI: Providers & Models → Providers**. Select a profile or choose **New provider**.
2. Enter the base URL (including any gateway path and `/v1`). For bearer authentication, paste just the token into **API key**. DataPug sends `authorization: Bearer <token>`. Leave **Request headers** blank unless your provider needs additional headers, one `Name: value` per line. If you supply `Authorization` yourself, leave **API key** blank. Enter the model ID or choose **Populate models** to send a single `GET /models` request with no SQL or redirects.
3. Choose **Remember API key and headers in system keyring**, then **Save & use**. Leave **Remember** off for a session-only secret.

Provider secrets stay inside DataPug's OS keyring / process memory and never enter `omp` process environments, `models.yml`, sandbox containers, Trusted host child shells, or logs. Interactive agent turns talk to your configured provider through DataPug's per-session loopback forwarder (`127.0.0.1`), which enforces `follow_redirects=False` and rejects echoed credentials (`CredentialEcho`).

## OMP runtime and workspace execution tiers

Interactive chat, SQL/dbt authoring, and **Fix with AI** run through the optional [oh-my-pi (`omp`)](install.md#optional-omp-agent-runtime) CLI in Protocol v2 RPC mode (`omp --mode rpc-ui`) with strict discovery and process isolation (`--no-tools --tools ask --no-extensions --no-skills --no-rules --no-mcp --no-lsp`, empty scratch `cwd`, scrubbed ambient env). All file, search, database, and dbt actions execute through DataPug's permission-gated host broker.

Choose **Settings → AI: Runtime & Sandbox → Workspace execution mode** per workspace:

| Execution tier | Default | What it allows |
| --- | --- | --- |
| **Confined overlay (no shell)** | Default | Full multi-file read/search/edit/create authoring over the authorized dbt project and virtual SQL/function drafts with **zero Docker dependency** and **no shell execution**. Proposed edits stay in the overlay until Apply, including optional auto-apply for eligible visible edits. |
| **Container sandbox** | Opt-in | Adds isolated shell/script execution inside a Docker/Podman container worker over the staged overlay (default-deny network, CPU/RAM/timeout bounds). Missing Docker never silently falls back to host execution. |
| **Trusted host** | Explicit opt-in | Runs host commands directly with local account rights (provider API keys stay scrubbed via the loopback forwarder). Clearly badged as uncontained; may modify files outside Apply. |

Missing or incompatible `omp` disables OMP agent chat only—native SQL, dbt runs, IntelliSense, and stateless OpenAI-compatible utilities (inline completion, page metadata, Document Project descriptions, evidence explanation, Dreams) remain fully usable.

## Ask about a page, dbt project, or local function

1. Open a SQL query, dbt model, or local function draft and press **Ctrl+J** (or **Ask AI**). Check the model, provider, attached context and execution tier above the transcript. **More** shows the full path, provider and optional sharing permissions. Without a provider, choose **Set up AI…** or **More → Settings**. Saving a provider doesn't send the draft. **Esc** leaves setup; **Esc** in chat returns to editing. No live database is needed to draft SQL.
2. Press **Enter** to send, **Shift+Enter** for a new line. During a turn, **Steer** interrupts it with your follow-up. **Cancel** stops work without undoing earlier actions. If you cancel a follow-up, the previous proposal returns for review, not automatic approval. Answer clarification or approval prompts in place of the composer. Use **Attach** in a dbt project to review evidence before sharing it instead of normal chat context.
3. Under **Review proposed files**, choose a file to inspect its edits. **Not written** refers to the remaining proposal, not earlier writes. Apply individual edits in the editor or use the scoped **Apply** in chat for the remaining bundle. Query drafts are separate from project files. Applying does not run the proposed SQL. If authorized dbt hooks are shown, the final Apply can run them in the listed order, including after auto-apply. Trusted host commands can change files independently of Apply.
4. When Git is unavailable for ShadowGit AI Review, DataPug captures an atomic pre-write **PublicationJournal** before writing host files (refusing publication if rollback capture fails), so AI edits can be rolled back without clobbering later manual user edits.

Reopening a workspace restores pending edits for review, including the remaining changes after a partial **Apply**. Select the original chat to see its proposed files. DataPug checks the original draft, project files and settings before offering **Apply** again. It never auto-applies restored edits or resumes the AI request.

Choose **Resume AI Review** to review changes already on disk. **Keep edit** resolves a review decision; it doesn't stage anything in Git. **Revert edit** changes the file. The bulk menu shows how many files its actions affect. Ending review while keeping files removes the comparison, not the edits.

If a file changes outside DataPug during AI Review, reverting an edit or a group of files requires confirmation. Choose **Cancel** or press **Esc** to keep the files and continue reviewing. **Revert Anyway** can discard external edits, including deleting a file added during review. If the files change again, review them before retrying. Files you [deleted after the AI write](dbt-files.md#delete-a-model) stay deleted.

### Structured questions and approvals

When the assistant needs clarification or permission (for example, saving a local function or running a dbt command), DataPug renders the RPC `select`, `input`, `confirm`, or multi-field `form` request natively:

- For a clarification, choose an answer with the arrows and **Enter**, or choose **Other** to type one. For approval, select a listed choice, then activate **Confirm choice**. Choosing an option alone doesn't approve it. **Cancel** stops the turn. There is no free-text approval.
- `secret:true` inputs mask typed characters and exclude them from chat transcripts.
- Unsupported UI requests auto-cancel safely so a session never hangs.

## Choose what chat may share and check

| Permission (**Settings → AI: Data & Execution Permissions**) | Scope and boundary |
| --- | --- |
| **Share schema metadata** | Exposes cached/refreshed table names, columns, types, FKs, and indexes (no row values). Disabling omits schema from chat, inline completion, and Document Project. |
| **Allow Query History in Chat** | Per-workspace opt-in (off by default). Chat can read or search only the 10 newest SQL entries in this workspace. Filters cannot reveal older entries. History is never sent to inline completion. |
| **Allow Sample Data** | Opt-in (off by default); controls bounded unordered table samples/profiles and row output in read-only SQL checks. |
| **Validate proposed SQL** | Enables offline lexical/Jinja checks plus PostgreSQL `EXPLAIN (FORMAT JSON, ANALYZE FALSE)` and plan-only server preparation. |
| **Allow read-only SQL execution** | Enables bounded read-only `test_query` execution (PostgreSQL/DuckDB read-only transaction; Cloudflare D1 `EXPLAIN` write-guard + bounded `SELECT`). Refused inside user transactions. |
| **Post AI Code Assistance Hooks** | Runs configured dbt hooks (`list`, `compile`, `run`, `build`, `test`) in exact order after Apply **only** when **Authorize dbt hooks** is explicitly enabled. Decoupled from SQL check booleans. |

### Run dbt commands from chat

With dbt enabled and a resolved target selected, chat can request `dbt list`, `compile`, `run`, `build`, `test`, or `debug` through DataPug's host **Runs** bridge. Each command/scope/target requires explicit approval (with optional task-scoped reuse for repeated checks on that exact scope). Protected targets remain blocked, and changing the target, project, or permissions revokes active approvals.

## Bundled assistant skills

DataPug bundles nine transparent skills used by chat and workspace launchers (previewable under **Settings → AI: Assistance & Skills → Bundled skills**):

- [sql-authoring](../datapug/ai/skills/sql-authoring/SKILL.md) — native PostgreSQL 18.7, DuckDB Parquet, and Cloudflare D1 SQLite query drafting and repair.
- [local-function-authoring](../datapug/ai/skills/local-function-authoring/SKILL.md) — source-scoped `@param` local function templates and explicit save approval.
- [dbt-model-authoring](../datapug/ai/skills/dbt-model-authoring/SKILL.md) — creating, editing, and converting SQL to dbt models and companions.
- [dbt-test-authoring](../datapug/ai/skills/dbt-test-authoring/SKILL.md) — incremental multi-file singular and schema data tests in the confined overlay.
- [dbt-macro-authoring](../datapug/ai/skills/dbt-macro-authoring/SKILL.md) — Jinja macro authoring and call-site updates.
- [dbt-repair](../datapug/ai/skills/dbt-repair/SKILL.md) — investigating failed dbt runs, fixing upstream root causes, and preserving legitimate data-failure tests.
- [diagnostic-repair](../datapug/ai/skills/diagnostic-repair/SKILL.md) — repairing Problems diagnostics on the active draft or reporting concrete blockers.
- [dbt-refactor](../datapug/ai/skills/dbt-refactor/SKILL.md) — multi-file dbt refactors and reviewed file moves without forced dummy model plans.
- [dbt-documentation](../datapug/ai/skills/dbt-documentation/SKILL.md) — bounded prose descriptions preserving authored YAML and schema structure.

## Bounded stateless utilities

Small single-shot utilities bypass OMP and use DataPug's minimal stateless HTTP transport (one attempt, no tools, bounded timeout/bytes, `CredentialEcho`-screened):

- **Page details** — manual or background title/description generation with a visible **Cancel** button for both paths; never edits or executes SQL.
- **Document Project** — opens with a deterministic offline metadata scan first; click **Write missing descriptions** explicitly to request batched AI descriptions for missing items.
- **Attach object / Plan node / Regression / Dreams** — sends only the exact reviewed attachment and current question, with no chat history or tools; usage is recorded under workspace **Utilities**.

## Per-chat model, effort, and usage

Select the model above the conversation or choose **More → Effort** to override the provider/model or unified reasoning effort (`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `auto`) for subsequent turns in that conversation. Switching providers uses the selected provider’s endpoint and credentials even when both providers offer the same model ID.

Use **+** or **Ctrl+N** in chat to start another conversation. Tabs appear when there is another conversation to switch to. **More** opens **History**, **Usage**, **Logs**, **Close chat** and, in an idle project chat, **Open dbt model as context**. Tab to **More** and press **Enter**, then use the arrow keys and **Enter** to choose, or **Esc** to go back.

Closing a tab keeps its draft and transcript; permanently deleting a chat removes its persisted transcript, OMP session artifacts, and overlay checkpoints. Startup restores interrupted tasks as interrupted and never auto-resumes provider or SQL requests.
