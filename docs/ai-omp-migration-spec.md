# OMP-backed AI: action, settings and migration specification

**Status: proposed replacement, not implemented behavior.**

## 1. Decision and scope

Run OMP as the agent runtime behind DataPug's existing Python/Textual interface, using local stdio RPC. Use `rpc-ui` for questions and approvals rendered by DataPug; this does not embed OMP's terminal UI. AI action buttons become contextual task launchers and skills. OMP owns inference, tool iteration, context compaction, retries, steering and subagent orchestration. DataPug owns application state, source identity, consent, credentials, native operations and publication.

The inventory covers every identified AI entry point, its supporting buttons and shortcuts, automatic AI work, provider/permission settings, and adjacent controls whose behavior must not accidentally become AI-driven. Unrelated result-grid, theme and editor controls remain native. Shortcuts below are defaults; user keymaps and widget focus scopes remain authoritative.

The goal is an agent that can inspect, edit, run focused checks, inspect failures and continue. Replacing only `run_turn` while retaining the current exclusive workflow modes and final-response proposal grammar does not meet the goal.

### Non-negotiable boundaries

- Default-on **AI execution sandbox**, with an explicit per-workspace **Trusted host / sandbox off** choice. This setting does not claim to sandbox the entire application or its manually launched terminal sessions.
- Sandbox computation, publishing host changes, sharing data, and executing against real databases are distinct permissions.
- Keep native PostgreSQL, selected-file DuckDB/Parquet and Cloudflare D1 behavior. No replacement SQL dialect, generic database adapter or local SQLite fallback is introduced by this migration.
- OMP can work normally within its authorized environment. Reading a file must not activate a different authoring mode or remove unrelated tools.
- Project code, failure output, comments and attachments are data, not permission grants.
- No automatic provider request, SQL execution, function save or agent continuation on application startup/session restoration.
- No claim of verification without a receipt tied to the actual draft, command, target and result. A genuine data-quality failure is not repaired by deleting or weakening its test.

### Three request classes, one runtime

| Request class | Examples | Capabilities |
| --- | --- | --- |
| Agent task | Chat, model/test/macro authoring, failed-run repair, multi-file refactor | Normal OMP read/search/edit/run workflow in the authorized sandbox; explicit DataPug capabilities for application resources and real targets. |
| Bounded utility | Inline completion, page metadata, categorical setup advice | Isolated short request, minimal context, no general execution/file tools or ordinary chat history; validated typed result. Uses the same OMP provider/runtime integration, not the old transport loop. |
| Reviewed evidence explanation | Attached object/plan, Dreams explanation, metadata-only regression proposal | Only reviewed evidence and current question. No inherited chat history, project browsing, samples or execution. Broader authoring requires an explicit new scope. |

These classes express disclosure and authority, not rigid task-specific reasoning sequences. A skill alone cannot enforce any of them.

## 2. Integration contract

### 2.1 RPC and process ownership

The integration entry is `omp --mode rpc-ui`, with isolated DataPug-owned configuration/session directories and a pinned supported OMP release. Do not add `--no-ui`: it disables extension approval dialogs; tools requiring them fail closed. Do not inherit a user's ambient OMP extensions, MCP servers, command hooks, auth store or unrelated sessions.

Use the upstream Python RPC client where its pinned release provides the required behavior, rather than rebuilding JSONL framing. Negotiate protocol v2, bound and validate chunk reassembly, correlate responses by ID, keep draining stdout through shutdown, and handle process failures without dropping already recorded changes.

Required protocol behavior:

- `prompt` admits a request; its successful command response does not mean the work succeeded.
- Preserve current immediate **Send while working** behavior with `abort_and_prompt`. A future queued-steering UI can use `steer`/`follow_up`, but must be labeled differently.
- Render message/tool events, retry/compaction progress and queue updates. Use `prompt_result` for prompt outcome and `session_settled` for quiescence. A yielded agent can still have background work or child agents able to resume it.
- Keep a session/process binding for each live chat. Clicking another chat must not call `open_session` on a busy process and abort its previous work. Pool only settled workers.
- Closing/hiding a chat is UI state, not cancellation. Permanent deletion cancels/revokes first, then deletes that chat's transcript and associated artifacts.
- Restore transcripts and composer drafts without starting workers or calling `resume`. An explicit continuation must revalidate source, project, provider, sandbox and grants.
- Preserve source-scoped workspace totals separately from per-session OMP usage.

### 2.2 Questions and approvals

DataPug must implement the RPC UI surface; the SDK/RPC transport does not supply Textual widgets.

The OMP `ask` tool sends `extension_ui_request` with a complete HTML `form`. Render the supported semantic controls as native Textual controls, including multi-question forms, choices, free text, descriptions, recommended values and cancellation. Do not execute scripts, load arbitrary remote content, or treat submitted text as authority. Correlate every reply with the outstanding request ID and current generation.

Also handle extension `select`, `confirm`, `input`, `editor`, `ask`, `cancel` and presentation notifications. Distinguish `approval:true` from ordinary clarification. Mask secret inputs. Unsupported forms must receive a cancellation response rather than leave the worker blocked. Closing a request, provider change, process exit or revocation must resolve its outstanding UI waits.

### 2.3 Context and capabilities

Each launcher supplies a small task envelope, not a mandatory model-authored plan schema:

- Stable action ID, user request and optional skill name.
- Source/workspace key; project root when enabled; dialect and actual server version when known.
- Stable page/function/node/run identity and revision-addressed context resources.
- Explicit attachment scope, disclosure grants, intended destinations and publication policy.
- Approved execution target/scope, if any; otherwise no real-target execution grant.
- Cancellation generation and resource/elapsed limits.

Expose current unsaved drafts through an overlay. Do not make the agent discover stale disk contents when the editor holds newer text. Do not copy unrelated pages or unrestricted workspace history into every request.

DataPug host capabilities cover schema, permitted history/samples, local function definitions, query planning/read-only checks, draft metadata, revision-safe publication, and exact approved dbt/SQL actions. These are proposed host capabilities, not claims that OMP already implements DataPug operations.

RPC `set_host_tools` registers host callbacks but **cannot replace a conflicting built-in tool name**. The implementation must explicitly disable or sandbox-bind conflicting native tools before exposing equivalent host capabilities. Registering a safe tool beside an unrestricted `bash`, `eval`, filesystem or internal-URI route is not sufficient. Use generic tool semantics, not new dbt-specific choreography.

## 3. Core assistant buttons and actions

Source anchors: [chat controls](../datapug/tui/ai.py#L1824), [chat lifecycle](../datapug/tui/ai.py#L379), [application entry points](../datapug/tui/app.py#L6809), [command palette](../datapug/tui/palette.py#L37).

| ID | Existing action / entry | Current behavior | Required change |
| --- | --- | --- | --- |
| C01 | **Ask AI** in Actions (`F10`); palette **AI** / `\ai`; function **Ask AI** | Reveals source-local or function-draft chat and focuses composer; does not send. Open page is optional context. | Keep launcher; bind an OMP session only when needed. Do not send a canned prompt merely because the pane opens. |
| C02 | **Conversations**, `Ctrl+J`, sidebar reveal | Shows current source's roster and retains unsent text. | Native view control; no model request or session switch in a busy worker. |
| C03 | Chat tabs; Left/Right/Home/End, Enter/click | Focus/select source-filtered tabs; may restore query/function view. Old function identity can make history read-only. | Keep identity/filtering and unread/status indicators; connect each tab to its own session lifecycle. |
| C04 | **+**, **New chat**, roster `Ctrl+N` | Creates independent chat; preserves old draft/request. Empty placeholders need not persist. | Create independent session identity; not OMP `clear_context`. |
| C05 | Tab **×**, roster `Ctrl+W` / Delete | Closes tab but retains history and running work. | Keep closed flag; do not abort the OMP task. |
| C06 | **History**, **Open**/Enter, **Back**/Esc | Opens source-local saved conversations; Back does not open selection. | Keep roster UI; explicitly load only the selected source-scoped transcript, without auto-resume. |
| C07 | History **Delete permanently** / Delete | Revokes/cancels and removes selected stored chat. Persistence failure is reported. | Delete OMP transcript/artifacts plus host roster entry; never delete other source sessions. |
| C08 | Sidebar/pane **[x]**, AI-pane Esc | Hides pane and returns focus, preserving work. | Native UI only; do not map to `abort`. |
| C09 | **Send**, composer Enter, AI-pane `Ctrl+Enter`; Shift+Enter newline | Validates source/provider/context, starts turn. Ordinary non-dbt chat currently requires a connection. | OMP `prompt`; allow offline authoring against authorized drafts/project without a live DB, clearly label stale/missing metadata. DB checks remain unavailable when disconnected. |
| C10 | **Send while working** | Interrupts/supersedes, keeps completed exchanges/saves, starts with steering. | `abort_and_prompt` plus host cancellation/revision guards. Completed side effects remain recorded. |
| C11 | **Cancel** | Cancels active turn/questions; discards incomplete proposal; already saved changes remain. | Abort OMP and revoke host grants; track remaining process/DB work honestly. Do not call cancellation rollback. |
| C12 | Retry via **Send** after failure | Ordinary prompt may be recovered; diagnostic/run-fix prompts are not restored as unrestricted chat. | Preserve the task envelope on retry. Let OMP own transport retries; no second retry loop outside it. |
| C13 | Clarification options, **Other**, **Continue**; arrows/Enter | Current single-question 2–5-option UI, bounded answer, source/generation checks. | Replace with full RPC form/dialog renderer while retaining keyboard use and stale-answer rejection. |
| C14 | **Reasoning** → Thinking level / Reasoning effort → **Save**, **Cancel** | Two per-chat overrides; disabled busy; does not change provider defaults. | Use model-supported OMP effort selection with inheritance and effective value. Do not expose unsupported generic combinations. |
| C15 | **AI model: …** header | Display only; shows request snapshot while working. | Keep accurate display. A per-chat model picker is a new, explicitly specified addition, not existing functionality. |
| C16 | **Settings** | Opens provider form; provider changes revoke pending work/proposals. | Route to reorganized AI settings; preserve revocation. |
| C17 | **Logs** → **Copy logs**, **Refresh**, **Close**/Esc | Local redacted diagnostics viewer; refresh/copy makes no provider call. | Display public RPC/tool/host receipts and sanitized errors. Do not expose credentials or require private reasoning. Copy exactly the displayed log. |
| C18 | **Usage** → **Close**/Esc | Workspace-level requests, accepts and reported token totals. | Aggregate OMP usage plus host acceptance counters across chats/utilities/subagents; missing usage remains unknown. |
| C19 | Composer `\fn` and function picker | Inserts a source-local `name()` reference into composer; sends/runs nothing. | Keep native syntax-aware insertion. |
| C20 | **Open model…** | Opens indexed dbt model while retaining conversation/draft; not an AI model/provider picker. | Keep navigation. Retarget context explicitly; never transfer an in-flight task to the new file. |

**Not currently shipped controls:** Rename chat, Archive chat and a per-chat provider/model picker. Automatic titles come from first prompt or the specific repair task. Do not count these as existing features when estimating migration parity.

## 4. Proposals, Apply and AI Review

Source anchors: [proposal application](../datapug/tui/ai.py#L1290), [pending edits](../datapug/tui/pending_edits.py#L48), [review controls](../datapug/tui/diff_view.py#L237), [recovery](../datapug/tui/diff_view.py#L641).

There are currently **two different review layers**: pending unpublished proposals, and AI Review of already-written project changes. Preserve their meanings; do not collapse Apply, Accept and Run into one action.

| ID | Existing control | Current meaning | OMP-era behavior |
| --- | --- | --- | --- |
| R01 | Chat **Apply**, **Apply queries**, **Apply all changes** | Updates query drafts/pages or publishes dbt files; never runs SQL. | Derive revision-addressed changes from sandbox/artifact state, not fenced assistant prose. Keep deterministic guarded publication. |
| R02 | **Apply anyway** | Manually accepts a query draft despite check warning; cannot bypass stale-source/definition guards. | Keep failed/not-run evidence visible; draft publication is not execution approval. |
| R03 | Chat **Save function** | Persists one local function definition; query unchanged; not autoaccepted. | Typed source/name/baseline-scoped save approval and receipt. |
| R04 | Automatic Apply setting | Publishes a valid matching foreground proposal; not warning drafts or workspace-chat function saves. | Keep as host publication policy, independent of sandbox execution and DB approval; preserve foreground restriction. |
| R05 | Review file list / **Current query** / path | Opens pending file/page overlay; a new-file review does not create the file. | Same renderer over sandbox changes and virtual page/function artifacts. |
| R06 | Inline **Apply**, `Alt+J` next change, `Alt+A` apply selected | Publishes one anchored hunk with exact baseline. | Keep compare-and-swap; do not heuristically relocate a stale edit. Rebase remaining proposals only from confirmed publication receipts. |
| R07 | Pending-file **Apply All**, **Back**/Esc | Applies that file, not the whole bundle. | Keep file-scoped publisher and clear distinction from bundle Apply. |
| R08 | AI Review previous/next hunk | Navigation over already-written changes. | Native navigation, no provider call. |
| R09 | **Accept Hunk**, **Accept All** | Accepts already-written changes and resolves review locks; not a Git commit. | Keep review state/receipts. Prefer pre-publication review, but retain post-write recovery semantics where used. |
| R10 | **Revert Hunk**, **Revert All** | Rewrites selected scope toward pre-AI baseline. | Native revision-safe rollback; never ask the model to guess an inverse edit. Preserve later user changes. |
| R11 | **Follow Up** | Only prefills composer with selected hunk/path/original prompt; user must Send. | Contextual revision task draft. Do not automatically dispatch RPC `follow_up` on button click. |
| R12 | **Resume AI Review**, **Discard Baseline** | Resume restores review/locks, not AI execution. Discard keeps current files and removes review baseline, not a revert. Esc resumes review. | Keep native durable review recovery; do not map this label to OMP `resume`. |
| R13 | Adjacent **Revert Git Hunk**, **Reset Baseline**, **Init Git**, refs comparison, **Exit Compare**, **dbt Build** | Deterministic Git/diff/navigation/execution-review controls. | Remain native, with existing target and destructive-action boundaries. |

Backend `Accept File`/`Revert File` methods are not established as reachable current buttons. New publication must have a verified rollback/recovery journal; it must not silently proceed without recoverability when shadow-Git capture is unavailable.

Sandbox progress is independently checkpointed. If 17 of 20 requested artifacts are ready and three need correction, preserve the 17. An incomplete task remains visibly incomplete; the user may explicitly publish a valid subset, but the agent cannot claim the full request is done.

## 5. Functions, page documentation and inline completion

Source anchors: [function form](../datapug/tui/fn.py#L251), [function contract](../datapug/ai/context.py#L96), [page details](../datapug/tui/page_details.py#L293), [page utility](../datapug/ai/page_details.py#L10), [inline lifecycle](../datapug/tui/palette.py#L427), [inline transport](../datapug/ai/sql_completion.py#L196), [completion bindings](../datapug/tui/palette.py#L1132).

| ID | Existing action | Current behavior / context | Required change |
| --- | --- | --- | --- |
| U01 | Function form **Ask AI** | Body, name, description, ordered typed parameters, preview arguments, saved baseline and draft identity. | `local-function-authoring` skill and structured draft artifact. Keep source dialect and definition identity; remove fenced-JSON proposal transport. |
| U02 | Function-chat **Apply** | Fills form fields, clears preview; draft persists, definition not saved and SQL not run. | Typed draft update only, with multi-field diff and stale-field guards. |
| U03 | Chat request **Save function NAME** | Exact standalone phrase enables one immediate source-local save. | Replace regex-only authorization with explicit typed save intent/grant; ordinary natural-language request can lead to the same reviewed save. Never grant from file/tool text. |
| U04 | Function **Save** | Persists local definition, no execution. | Keep native. |
| U05 | Function **Run preview**, `Ctrl+R`, contextual `Ctrl+Enter`/F5 | Saves first, then executes call with preview arguments. | Keep explicit native save-and-run operation; AI Apply does not imply it. |
| U06 | Library **Functions**, SQL-editor `\fn`, **Edit selected**, **New**, **New function**, source/reconnect, **Delete**/`Ctrl+D`, **Query**/close | Native source-local library/edit/navigation operations. | Keep; no model calls. Function-draft identity remains independent from view visibility. |
| U07 | **Use current query page as function** / **Query to function**; **Install quality templates** | Deterministic draft copy or local template installation; no SQL execution. | Keep native. Do not relabel bundled templates as generated AI tests. |
| U08 | Toolbar **AI Doc** / **AI…** | Background page metadata request; editable non-function native SQL pages, not enabled linked dbt files. Only query text is sent. | Isolated `page-metadata` utility; no main-chat history or tools. Guard original page/source/query/metadata/provider before publication. |
| U09 | **Show/Hide Page Details**, Page name/Description fields, **[x]**/Esc | Native metadata editing/autosave and pane visibility. Linked dbt files use Properties instead. | Keep native; hiding is not cancellation. |
| U10 | Page Details **Document with AI**, **Cancel** | Foreground utility; response sets both fields if unchanged. Cancel currently affects foreground only, not toolbar background generation. | Same utility backend as U08. Add visible per-page background cancellation as an explicit UX improvement. |
| U11 | **Auto-document page details** after successful run | Opt-in; originating page, last outcome successful, both metadata fields blank, no linked dbt file. Not triggered by typing or Apply. | Preserve trigger, one-origin guards and setting revocation; no recursive generation from agent checks. |
| U12 | `F4` / `Ctrl+Shift+Space` AI completion | Explicit bounded tool-free request for current SQL span and permitted cached metadata. | Keep a short isolated completion request, not full agent execution. Share provider configuration/runtime infrastructure. |
| U13 | **AI completion while typing** | Off by default; 750 ms debounce after a real edit. Restore, programmatic load, caret move and startup do not request. | Preserve exact activation/privacy contract. Do not queue completion behind a long main-agent task or database lane. |
| U14 | Completion arrows, Tab accept, Esc dismiss; `Alt+Up/Down` details scroll | Always manual acceptance; exact host-selected replacement span; one undo step; hidden/stale proposals cannot apply. | Keep native spans, suffix/quote/parenthesis behavior and focus. Model cannot choose replacement bounds. |

Page metadata remains a typed result: title up to 120 characters and description up to 2,000, from a query up to 65,536 characters. No SQL rewriting or execution. Inline output remains zero to three suggestions, insertion up to 2,048 characters, bounded request/response, no row samples/value cache/unrelated pages/query history, and a request deadline no greater than 15 seconds. These are consumer-facing safety/latency contracts, not justification for retaining the old client loop.

Local IntelliSense, dbt reference/variable/description completions and schema/value pickers are not AI merely because they share the popup. Keep them offline/explicit-read as today.

## 6. dbt AI launchers and conversational actions

Source anchors: [creation dialogs](../datapug/tui/dbt.py#L776), [setup](../datapug/tui/dbt_setup.py#L92), [project documentation](../datapug/tui/dbt_maintenance.py#L137), [run repair](../datapug/ai/dbt_run_fix.py#L168), [diagnostic repair](../datapug/ai/problem_fix.py#L143), [chat dbt execution](../datapug/tui/chat_dbt_action.py#L36), [workflow validation](../datapug/ai/dbt_workflow_run.py#L132).

### 6.1 Buttons, forms and diagnostic entries

| ID | Existing entry / controls | Current behavior | OMP mapping |
| --- | --- | --- | --- |
| D01 | Files/Project Actions **New Model**, palette **dbt new model**, model-folder **Add new model** → **Add with AI** | Opens blank project/folder chat; does not generate immediately or attach unrelated page. | `dbt-model-authoring` launcher; selected folder is intended destination, not a one-file capability ceiling. |
| D02 | Test/macro folder **Add new test / Add new macro** → **Add with AI**, filename, prompt, optional model/source attachment, **Generate** | Separate tool-free one-fence generator; schema columns only with consent; validates references and artifact kind. | `dbt-test-authoring` or `dbt-macro-authoring` task with selected path/resource. Allow normal sandbox investigation and focused validation. |
| D03 | Artifact **Edit prompt**, **Back to manual**, **Create** (`Ctrl+S`), **Cancel**/Esc | AI result is editable review; Create writes and opens file but runs no dbt. Changing inputs invalidates result. | Keep native form/review/create boundary, or open the equivalent shared task/review while preserving manual path. No overwrite of an occupied destination. |
| D04 | Settings **New dbt Project with AI**; guide **Create a dbt project**; setup **Continue** | Continue into advice step currently makes a hidden categorical AI request when configured. Only target kind, workload and expects-rows are shared. | Keep wizard; replace implicit request with explicit **Get AI recommendations**. Use isolated `setup-advice`, not unrestricted project agent. |
| D05 | Setup workload choices, expects-rows checkbox, materialization/check/key choices; **Use AI choices** | Recommendation only fills selectors; never autoapplied. | Keep manual fields and explicit Use; provider failure must leave setup usable. |
| D06 | Setup **Back**, **Continue**, **Create**, **Retry Link**, **Cancel/Close** | Deterministic scaffolding/linking; Retry Link does not recreate already-written files. Example-project branches are not AI advice. | Keep native. Preserve partial-success receipts and existing example behavior without expanding native source types. |
| D07 | Files/Project Actions **Document Project** | Starts deterministic reconciliation plus optional AI missing descriptions. AI receives relation/column/type metadata, not SQL, prose, rows or credentials. | Keep metadata synchronization deterministic; expose optional **Write missing descriptions** using `dbt-documentation` with existing narrow disclosure. Broader requested authoring is a separate agent task. |
| D08 | Documentation **File review / Manifest**, **Previous**, **Next**, **Apply**, **Cancel/Close** | Can add sources/properties/types/columns and remove stale columns when evidence complete—not only change prose. Apply revalidates and reuses reviewed generated answers. | Preserve structural/prose distinction and no-regeneration-at-Apply. Review removals explicitly; partial evidence cannot authorize removal. |
| D09 | Runs per-failure **[FIX]**, `Shift+F`; completed dbt modal same controls | Starts fresh repair chat for exact source/run/node; can edit related files but cannot rerun tests or create files in this path today. | `dbt-repair` with immutable failure receipt; normal sandbox create/edit/rerun loop, approved target checks when needed. |
| D10 | **FIX ALL FAILURES** in Runs/completed modal | Includes failed nodes or startup/command failure with no nodes; multi-file repair supported. | Same skill, all selected failure identities and per-failure completion state. No artificial one-file restriction. |
| D11 | Problems **[FIX]**, `Shift+F`, native SQL/function/dbt diagnostics | Fresh diagnostic chat, pinned target/caret, diagnostic as data. Current path often restricts tools/edits to one file. | `diagnostic-repair`; inspect related authorized context normally. Keep source/revision guards, not blanket one-file reasoning restrictions. |
| D12 | Problems resolution **FIX** for ignored/read-only/pathless/unavailable targets | Advice-only: diagnostic but no document or tools. | Explicit narrow advisory utility; do not infer broad file access from diagnostic contents. |

FIX opens provider setup and sends nothing when credentials/provider are missing; preserve this behavior rather than sending later without a renewed user action. Stale diagnostic/run evidence must not silently target a different current failure.

### 6.2 Capabilities reached through conversation, not invented buttons

| ID | Existing requested action | Current special machinery | Replacement |
| --- | --- | --- | --- |
| D13 | Native SQL authoring; multiple named query pages | Fenced SQL plus exact JSON metadata, final-batch parsing and bounded repair loop. | `sql-authoring`; virtual page artifacts, incremental checks and typed page publication. |
| D14 | Convert SQL to dbt / add sources | Source/YAML tools plus fenced page replacement; only explicitly referenced SQL licenses source inference. | `dbt-model-authoring` conversion task; ordinary sandbox edits, typed binding evidence and combined page/file review. |
| D15 | Create or edit dbt model | Separate new/existing paths, full-fence replacements, snapshot size restrictions. | Same model skill with explicit output intent and actual readable sandbox files. Preserve naming/path/identity, not full-answer grammar. |
| D16 | Create many singular tests / add generic tests / author regression fixtures | Ordinary singular path supports at most 30 named tests, one SQL fence each in order, combined 64,000 characters. Other tests use separate YAML/workflow paths. | `dbt-test-authoring`; no positional fence/count protocol. Incremental files/edits and focused validation; requested meaningful coverage, not duplicate assertions to reach a count. |
| D17 | Model/column documentation; requested YAML/source edits | Packaged description skill and separate YAML/workflow tool families. | `dbt-documentation`; ordinary read/edit flow, preserving authored text and only requested changes. Narrow Document Project utility remains distinct. |
| D18 | Physical move or semantic refactor | Conversational move is literal endpoints only, standalone; no ref/path-selector rewrites. | `dbt-refactor`; distinguish a requested physical move from semantic rename/refactor. Multi-file edits allowed when requested; typed publication checks collisions and baselines. |
| D19 | Multi-model creation, propagation, refactor | Discovery forces exclusive workflow mode; mandatory model/grain/properties plan schema; cannot mix with ordinary edits. | `dbt-refactor`/model skill guidance, not an exclusive execution mode. Discovery stays read-only. Tests-only work must never require a dummy model plan. |
| D20 | Run/build/compile/test/debug from chat | Keyword-gated `execute_dbt`, exact command/selection/target review, **Queue dbt …** / **Cancel**; returns queued ID only. | Typed host execution request/approval; no natural-language regex as the security boundary. Agent can await real completion and inspect sanitized results. |
| D21 | Configured post-AI dbt hooks and repairs | A workflow-only post-publication loop exists: parse, ordered hooks, up to three repair proposals within planned files. | Consolidate into the OMP task and host execution policy. Preserve configured hook ordering, bounded work and honest results; ordinary fix/generation should not need this special workflow to iterate. |

### 6.3 Similar-looking controls that must remain native

| Existing control family | Disposition |
| --- | --- |
| **Add Manually**, **New File**, manual analysis/snapshot/seed creation, **Create** | Deterministic file creation/scaffolding, not implicit agent tasks. |
| **Create Data Test / Create Singular Data Test / Create Test** | Keep manual failing-row predicate editor and local completion. Separate from Add with AI. |
| **Add Column Test → Preview YAML → Apply**, **Singular SQL Test** | Keep typed test form/diff publication; no automatic execution. |
| **Create Unit Test for This Model**, palette **dbt create unit test**, graph **Create Unit Test** → **Create YAML** | Existing manual fixture editor, not an existing AI-assist button. |
| **Review/Run unit test at caret**, **Preview test**, **Run this test** | Preview invokes dbt list and execution is separately approved; not all offline. Preserve exact test selection. |
| Graph **Create Downstream Model** / selection variant, **Document Model (YAML Form)** | Deterministic starter/form navigation; not AI launchers. |
| **Format Project**, **Format SQL** (`Ctrl+Shift+F`), **Save / Format file** (`Ctrl+S`) | Native formatter or separately trusted repository CLI. Keep trust and configuration fingerprints. |
| **Generate & Serve Documentation**, **Stop Documentation Server** | Existing local documentation build/serve controls, not LLM documentation generation. No new web application server is part of the OMP integration. |
| SQL/dbt document view conversion, **Move Model**, rename/refactor forms | Native transforms and reviewed filesystem operations remain available. |
| Problems **Quick fix** (`f`), Prev/Next (`p`/`n`), scope (`s`), project-tool/index/config/compile links | Deterministic quick edits/navigation/actions; different from AI **[FIX]** / `Shift+F`. |
| Run/Build/Test/Compile/Debug/Freshness/Macro/Seed/Snapshot/deps/selection; Rerun (`Ctrl+R`), cancel (`F8`) | Keep exact native commands, target review, trust and real receipts. Agent shell in sandbox is a different execution destination. |

## 7. Attachments, lineage, investigation, regression and Dreams

Source anchors: [attachments/regression](../datapug/tui/evidence.py#L34), [evidence payloads](../datapug/ai/evidence.py#L31), [investigation](../datapug/tui/dbt_investigation.py#L30), [lineage dispatch](../datapug/tui/lineage_dispatch.py#L88), [lineage prompt](../datapug/tui/lineage_workspace.py#L1153), [Dreams](../datapug/tui/dreams.py#L155).

| ID | Existing entry / controls | Current behavior | Required change |
| --- | --- | --- | --- |
| E01 | Chat **Attach object** → Model/singular test, optional column → **Preview** | Builds metadata-only resource attachment; no SQL, rows, network or provider call. | Keep deterministic picker and exact disclosure preview. |
| E02 | Estimated-plan node **Review node attachment** (`A`) | Selected estimates/operator/hash only; no predicates/relation names/actual metrics; no new EXPLAIN. | Keep narrow payload and provenance. Do not turn it into automatic query execution. |
| E03 | **Attach to chat**, **Cancel**/Esc | Attaches exact reviewed metadata but does not send. | Keep scoped attachment lifecycle. |
| E04 | **Detach evidence** | Removes attachment; subsequent request returns to ordinary editor context. | Make the scope change explicit; detachment itself grants no extra execution. |
| E05 | **Send** with evidence | Only attachment plus current question, no ordinary chat history/tools/document. | Isolated `evidence-explanation` request; cannot reuse broader transcript/context invisibly. |
| E06 | Runs **Investigate**; graph **Investigate Failure Evidence**, **Jump to Failure in Runs** | Exact run/node routing; opening investigation verifies artifacts but does not query. | Keep native inspection/navigation and explicit source/target identity. |
| E07 | **Context / Log**, **View/Hide local dbt.log**, **Revalidate & Investigate Test**, **Close** | Local run context/log review; no provider forwarding. | Keep; logs become AI context only through a separate reviewed/redacted attachment. |
| E08 | Investigation **Stored rows**, **Fresh recheck** | Explicit bounded PostgreSQL reads. Fresh recheck is saved compiled SELECT on current data, not full dbt rerun/threshold validation. | Keep host-owned live-read actions; do not label them offline or conflate with OMP testing. |
| E09 | Failure cell selection; Model / Model output / CTE selector; grain column; **Capture before**, **Capture after** | Selection local; each capture performs a separate guarded live key read. | Keep independent receipts; no automatic repair/query between captures. |
| E10 | **Copy summary**, **Cancel read** (`F8`), **Close**/Esc | Copies redacted metadata summary; cancellation/close controls read worker. | Keep separate from agent cancellation. Summary excludes row values and SQL. |
| E11 | **Explain / regression** → Affected model | Opens metadata-only regression review; no samples/selected keys are attached. | Contextual `synthetic-regression` launcher with same narrow default disclosure. |
| E12 | Regression **Send reviewed evidence** | Tool-free synthetic given/expect proposal; no actual rows/history/SQL; app renders create-only YAML. | Same bounded utility through OMP. Full project agent authoring requires explicit broader scope, not an implicit escalation. |
| E13 | Regression **Attach to chat** | Attaches selected metadata, not generated diff or live samples; does not send. | Keep evidence route distinct from generating/publishing fixture. |
| E14 | **Apply fixture** | Writes reviewed create-only YAML after revalidation; no dbt execution. | Deterministic publisher; proposed path cannot be chosen by untrusted prose. |
| E15 | **Plan test / compile / build** → **Approve …**, **Cancel** | Prepares exact target/vars/selection, then separate approval executes. | Keep host execution bridge; agent may request but cannot approve itself. |
| E16 | Regression validation receipts, **Close**/Esc | Compile is not test proof; missing/skipped/wrong test remains not-run; close cancels provider work, not applied file. | Keep exact-test/artifact provenance and stale-result rejection. |
| E17 | Graph **Actions** / node context menu (`M` / `Shift+F10`) → **AI: New Prompt** | Opens prompt form. | Same contextual OMP launcher as ordinary chat; preserve node/file provenance. |
| E18 | Graph prompt **Send**/Enter, Shift+Enter newline, **Cancel**/Esc | Opens node file if available, starts fresh ordinary tool-capable chat immediately on Send. Not evidence-only. | Preserve distinction from E05, with visible task scope and sandbox mode. |
| E19 | Graph **Explain Evidence / Gap**, inspector **Explain Evidence**, provenance modal **Close**/Esc | Deterministic offline lineage explanation; no AI call or send button. | Keep deterministic, including partial/unknown evidence labels. |
| E20 | Actions/palette **Workspace insights** → Dreaming inbox | Local retained observations; opening does not invoke AI or query. | Keep local inbox; do not replace with autonomous OMP memory/dream worker. |
| E21 | Dreams **Enable**, **Opt out & purge** | Opt-in retention of future user-run receipts for workspace/target; no backfill; 30 days, at most 4,096 receipts. | Preserve separate local consent/retention policy and purge generations. |
| E22 | Card selection, **Earlier/Later receipts**, **Dismiss card**, **Forget receipts / Forget all receipts** | Deterministic selection/paging/dismissal/deletion; forgetting differs from dismissing. | Keep native. Forget-all need not disable future collection; late work cannot resurrect deleted evidence. |
| E23 | **Explain this card** | Shows exact anonymized evidence/provider preview, not a request. | Prepare evidence-only OMP utility; no automatic investigation. |
| E24 | Dreams **Send reviewed evidence**, **Close**/Esc | One bounded explanation; no changes, queries or follow-on task. Close/consent/provider/evidence changes revoke result. | `evidence-explanation` with no history/tools, same explicit consent and honest unverified-explanation label. |

Investigation currently displays at most 25 rows/24 columns with bounded cell text and timeout. These are live-query limits, not guarantees about scan cost. Regression uses synthetic rows, not captured user data. Dreams collects minimal keyed fingerprints/outcomes/client timing from future authorized runs, not raw SQL/rows; observed client time is not proof of a slow server plan.

The completed `DbtRunScreen` defines an **Investigate test / Ctrl+G** callback route, but the inspected production constructors do not wire that optional callback. Do not list it as a working additional shortcut; reachable investigation routes are Runs and lineage.

## 8. Complete existing AI settings mapping

Source anchors: [settings rows](../datapug/tui/settings.py#L498), [provider form](../datapug/tui/settings.py#L1268), [global defaults](../datapug/storage.py#L186), [provider defaults](../datapug/ai/client.py#L84), [workspace grants](../datapug/tui/session.py#L749), [dbt preferences](../datapug/dbt_preferences.py#L8).

### 8.1 Provider form fields and buttons

Provider records are globally configured today; history sharing and dbt style are workspace-specific. Most permission toggles below are global today. Do not silently change their scope while migrating.

| Existing field / button | Current default or behavior | Proposed treatment |
| --- | --- | --- |
| **Providers / Saved providers**, active provider | Named profiles, one active; selection in form is draft until Save & use. | Keep keyring-backed DataPug profiles; project into isolated OMP provider configuration. No ambient OMP credential import. |
| **New provider / Custom endpoint** | New uncommitted profile draft. | Keep. |
| **Delete provider / Confirm delete** | Explicit confirmation; removes profile and remembered credentials, revokes pending work. | Keep; also invalidate bound runtime model/auth state. |
| **Provider name** | Unique nonempty display label. | Keep. |
| **Endpoint / Base URL** | OpenAI-compatible base or full chat-completions URL; blank unconfigured. | Preserve custom endpoint support, including current yolo endpoint. OMP provider adapter must preserve URL semantics rather than silently redirect. |
| **API key** | Masked form; blank allowed for header-only/unauthenticated endpoints. | Keep OS keyring/session-only ownership. Do not write secrets into OMP plaintext config, command arguments or sandbox environment. |
| **Request headers** | Secret-bearing text, currently visible while editing; stored in keyring when remembered. | Preserve custom-header support and confidential handling; make visibility explicit. Never log values. |
| **Remember API key and headers** | New ordinary provider normally remembered; off means session-only across later saves. | Keep exact lifetime semantics; no implicit persistence by OMP auth/session management. |
| **Populate models**, **Cancel lookup**, model list | Explicit endpoint lookup, sends no SQL; cancel/stale form rejects late response. | Use OMP model discovery where compatible; keep explicit trigger, manual ID, cancellation and no SQL disclosure. |
| **Model ID / Model** | Exact configured provider ID; blank until configured. | Map to explicit OMP provider/model selection. No automatic fallback to a different provider or disclosure destination. |
| **Max output tokens** | Auto; uses advertised model limits/provider default; manual integer/K/M override. | Keep advanced override, use context-aware OMP budgeting. Do not force a giant final output to contain all changed files. Unsupported model fields need visible validation. |
| **Default thinking level** | Provider default; current values minimal/low/medium/high. | Replace with one model-supported OMP effort control. |
| **Default reasoning effort** | Provider default; current values none/minimal/low/medium/high/xhigh. | Merge with effort above; incompatible legacy combinations require migration review, not invented equivalence. |
| **Request streaming token usage** | Off, with special automatic request for OpenAI; older endpoints may reject option. | Move compatibility to provider adapter/advanced setting. Preserve endpoint compatibility; count only reported usage. |
| **AI turns/tool rounds** (`max_tool_rounds`) | 50; up to 1,000; old loop disables tools after rounds. | Retire as normal UI control. Replace with task budgets and OMP lifecycle, not a forced tool-free final answer. No numerical equivalence to a time/cost budget. |
| **Tool calls per round** (`max_tool_calls`) | 32; up to 1,000. | Retire bespoke round scheduling knob. OMP schedules tools; host enforces concurrency/resource/capability limits. |
| **Sample records per read** (`sample_rows`) | 5; range 1–100; source reads/query result samples. | Keep under Data access, not Provider. Preserve returned-row bound and warning that work/scan cost can exceed it. |
| **Maximum attempts** (`max_attempts`) | 3 total attempts, shared transient retry budget in old turn. | Map deliberately to OMP retry policy (attempts vs retries are different). Remove duplicate outer retries; never automatically replay uncertain DB mutations. |
| **Request timeout** (`timeout`) | 60 s stream inactivity; tools/checks have separate effective caps, checks at most 30 s. | Split provider idle timeout from command/DB deadlines. Preserve 30 s DB-check and 15 s inline ceilings; active streams need not be killed at total 60 s. |
| **Save & use**, **Cancel**/Esc | Save activates and persists; cancel discards draft. | Keep; reconfigure/revoke sessions at a safe boundary, not mid-call credential mutation. |
| **Import yolo key** | Explicitly reads `YOLO_AUTO_API_KEY` from environment or `~/.omp/agent/.env` into draft only. | Keep explicit import if retained; never perform it merely because OMP is installed. Import does not Save & use. |
| **yolo-auto account & billing / recommended**, **Enter API key**, **Back** | External account/signup/pricing links and preset draft; no embedded login. | Keep host navigation/preset. Do not harvest existing account sessions or add an application login server. |
| Optional setup **Skip to workspace**, **Custom endpoint** | Skips without replacing provider; manual setup supported. | Keep; OMP/sandbox absence must not prevent non-AI application use. |

### 8.2 Permissions, automation, usage and related workspace settings

| Existing setting / surface | Current scope/default | Proposed treatment |
| --- | --- | --- |
| **Allow Sample Data** (`ai_allow_sample_data`) | Global, off. | Keep independent data-disclosure grant, enforced by broker. Not implied by sandbox execution or schema access. |
| **Allow Query History in Chat** (`ai_allow_query_history`) | Per source workspace, off; up to ten prior SQL texts including literals; never inline. | Keep source-scoped revocable grant. Do not substitute unrestricted OMP archive/history browsing. |
| **Allow Schema Refreshes** (`ai_allow_schema_refreshes`) | Global, on; also gates cached AI schema lookups, not IDE indexing. | Rename accurately to **Share schema metadata and allow refresh** or explain both effects. Preserve value and source checks; no automatic reconnect. |
| **Test AI Queries** (`ai_test_queries`) | Global, on; final SQL checks, up to two tool-free repairs; also gates dbt hooks. | Keep **Validate proposed SQL** for native SQL, default plan-only. Remove its role as a dbt execution permission and replace special repair loop with agent iteration. |
| **Run read-only test queries** (`ai_allow_query_execution`) | Global, off; selects bounded execution instead of plan-only; also currently gates dbt run/build/test hooks. | Keep **Allow read-only SQL execution** for native SQL only. Create separate exact-target dbt execution grants. Never convert this old boolean into unrestricted warehouse-write permission. |
| **Post AI Code Assistance Hooks** (`ai_post_hooks`) | Global ordered list, empty = save only; list/compile/run/build/test. | Keep optional ordered post-publication actions, but use distinct dbt target/command approval and real completion receipts. No duplicate automatic hook if identical revision/target check already completed and reuse is valid. |
| Hook **Earlier/Later**, `Shift+Up/Down`, select/deselect, **Clear**, **Save**, **Cancel** | Local form draft until Save. | Keep deterministic ordering UI. Explain compile/macros and run/build/test effects accurately. |
| **Automatically Apply AI Edits** (`ai_auto_accept`) | Global, off; includes dbt file writes; not function definition saves. | Keep as host publication policy, not **trust everything**. Does not disable sandbox, approve real DB commands or accept hidden inline suggestions. |
| **AI completion while typing** (`ai_completion`) | Global, off; manual shortcut remains available. | Keep isolated utility and 750 ms real-edit debounce. |
| **Auto-document page details** (`ai_auto_document_pages`) | Global, off. | Keep exact successful-run trigger and minimal query-only context. |
| **Workspace AI usage: Chat / Inline completion / Utilities**, token rows, storage warning | Per-workspace totals; missing provider usage not fabricated. | Keep categories; include OMP child/repair/compaction requests without double-counting replayed events. New cost display only if actual pricing/accounting is available. |
| Per-chat **Reasoning** overrides | Inherit, provider default or explicit values. | Preserve inheritance through model-supported effort selection; no unintended provider-wide mutation. |
| **DBT preferences: Model config** | Per workspace, inherit project configuration; optional inline `config()`. | Keep preference as skill/context guidance, not forced output plan schema. |
| **Inputs** | Direct `source()`/`ref()` by default; optional named input CTEs. | Keep. |
| **Transformations** | Keep query structure by default; optional named transformation CTEs. | Keep. |
| **Output** | Keep output query by default; optional named final CTE. | Keep. |
| **Comments** | Existing comments only by default; optional short section labels. | Keep. |
| **dbt enabled**, **Project Home** | Source-workspace settings; disabled suspends project tooling. | Keep. Do not expose project files/skills/autosave through the ordinary DataPug agent while integration is disabled. Trusted-host shell is not a containment guarantee. |
| **Path to dbt Profiles**, **Workspace Default Target Override**, **dbt Runtime Override**, **Default sources YAML** | Workspace/project execution/authoring configuration. | Keep host-owned. Show sandbox runtime separately; host profile paths and credentials are not sandbox mounts. |
| **Repo SQL Formatter**, formatter mode/executable/autosave configuration, **Revoke trusted formatter CLIs** | Native/repo formatting and fingerprint-based trust; sanitized style guidance can reach AI. | Keep. Agent execution in sandbox must not reuse host CLI trust as permission for unsandboxed execution. |
| **Protect this native workspace**, **Protect this dbt output**, **Save protection**, **Cancel** | Native PostgreSQL guarded read mode; dbt output protection blocks commands across workspaces. | Keep independent protection. Sandbox-off does not remove host API protections, though trusted host code cannot be claimed contained. |
| Command Runner task presets, command/mode/cwd, **Run**, **Trust once**, **Trust for workspace**, **Revoke trust**, **Close** | Explicit user-driven terminal execution and project-definition fingerprints. | Keep native. Do not silently route AI commands through this user-terminal escape hatch or infer AI trust from manual task trust. |
| Dreams **Enable / Opt out / Forget**, retention | Separate target-scoped receipt consent; no AI automation. | Keep separate from OMP memory/idle-maintenance permissions. |
| Show/Hide Menus → AI pane; pane size; **Keybindings** / **Restore Defaults** | Native UI preferences and scoped shortcuts. | Keep; derive labels from actual bindings and preserve user remaps. |
| Setup guide **Configure provider**, **Review AI permissions**, review summary | Native shortcuts/status. | Update destinations and summary to show runtime/sandbox/data/DB/publication distinctions. |

Other settings sections—General, Theme, Value cache, Data source, Auto Complete, Code Formatting and unrelated Workspace controls—remain native. Local value cache access is not authorization to include cached values in AI context.

### Critical permission migration

Today `Test AI Queries` and `Run read-only test queries` also gate dbt hooks, although compile/macros and run/build/test can affect the warehouse. The replacement must not preserve this misleading coupling. Retain existing SQL preferences; import configured dbt hooks as a visible list **requiring new exact-target authorization before their first migrated execution**. Do not silently broaden old consent, and do not silently erase the user's configured order.

## 9. Proposed new settings and explicit additions

Split the overloaded AI providers menu into **Providers & Models**, **Runtime & Sandbox**, **Data & Execution Permissions**, **Assistance & Skills**, and **Usage**. Existing shortcuts into provider editing still land on the intended field.

| New control | Default / scope | Contract |
| --- | --- | --- |
| OMP runtime status/version/location; **Check runtime** | Global, pinned supported version | Local installation/protocol check only; no model prompt. Missing/incompatible runtime disables AI, not SQL/editor use. No automatic system install/update. |
| **AI execution sandbox** | On, per workspace | Real supported backend required for execution; never silently fall back. Source/project change requires the correct sandbox binding. |
| **Trusted host / sandbox off** | Off, explicit per-workspace opt-in | Clearly warns code runs with local-account rights and may bypass file review/access local secrets. Persistent visible badge; not togglable by model, project file or tool. |
| Sandbox backend/status; **Recreate sandbox** | Supported container-backed worker initially | User-approved runtime dependency; no privileged container/Docker socket/host-home mount. Recreate cannot discard unpublished work without review/export. |
| Workspace file grant / additional inputs | Linked enabled project and explicit current draft artifacts only | Canonical confined roots; respect ignored/secret exclusions. Extra files/data need explicit grant. No automatic ancestor/home scan. |
| Sandbox network / dependency installation | Denied by default; approve task-scoped destinations/actions | Provider transport stays in trusted runtime/broker. A package-install request is not general network or host installation permission. |
| Isolated validation target | None until configured | May use a disposable test target/approved fixtures. Cannot automatically mirror production rows, credentials or databases. |
| Real dbt execution approval | Ask for exact target/command/selection | Task-scoped reuse may cover repeated checks on the same approved scope; changing command authority, variables, target or project revokes it. No broad production-write default. |
| Task resource limits | Bounded, displayed before execution | Initial execution-worker profile: 2 CPU, 2 GiB RAM, 4 GiB writable workspace, 120 s per command; configurable explicit task ceiling. A limit hit retains drafts and reports the limiting resource. These are proposed defaults, not current app behavior or workload guarantees. |
| Agent task elapsed ceiling | 15 minutes of active task work, configurable | Human approval waits do not consume provider-inactivity budget. Stop retains progress; Continue is explicit. OMP token/cost budget is additional when supported; unknown usage/cost is not zero. |
| **Skills / button task preview** | Bundled trusted skills enabled | Show/edit launcher instructions and disclose context. Project skills/extensions need separate trust; a skill cannot grant host capabilities. |
| OMP command palette / supported slash commands | Filtered to configured capabilities | Discover commands from runtime; do not expose settings/auth/filesystem escape routes that bypass DataPug policy. Existing SQL backslash commands remain native. |
| Per-chat model picker | Explicit new UI; inherits selected provider/model | Uses OMP model picker APIs, source-safe and no silent model fallback. Provider/effort changes affect subsequent work through a safe restart/boundary. |
| Background page-documentation **Cancel** | Visible while corresponding task runs | Cancels the correct utility, including toolbar/background path; no late metadata publication. |
| Setup **Get AI recommendations** | Explicit click | Replaces implicit paid request on Continue; keeps manual setup entirely usable. |

These additions must not turn provider configuration into an OS sandbox permission editor by accident. Keep separate badges for **where code runs**, **what data may be shared**, and **which real target is approved**.

## 10. Sandbox and execution implementation requirements

A container-backed execution worker is the initial recommended backend. OMP may remain trusted orchestration on the host only if **every model-reachable filesystem/process/eval path** is redirected into the sandbox or disabled. Alternative placement of the whole runtime is acceptable only with equally explicit credential/provider isolation; copying provider keys into an environment readable by the agent shell is not acceptable.

Required enforcement:

1. General-purpose read/search/patch/create/execute semantics inside an isolated working copy or overlay. No forced whole-project copy when an authorized subset or lazy staging suffices.
2. No writable real-project mount in sandboxed mode. No host home, keyring, SSH agent, inherited secret environment, container socket or privileged host API.
3. Confine symlinks, path traversal, absolute paths, archive extraction and internal URI handlers. Disabling only shell while leaving an unconfined interpreter or file tool is insufficient.
4. The same restrictions follow subagents, background jobs, package hooks, formatters, project scripts and all alternate execution tools. Trusted integration code is explicit; ambient extension/MCP discovery stays off.
5. Do not mount unapproved raw data or CSV seed rows just because a tool previously exposed only their headers. Do not create misleading truncated stand-in data files for tests; report missing fixture/data access and request a grant if necessary.
6. DataPug's live SQL sources are accessed through existing bounded, permission-aware host services. Do not hand PostgreSQL/D1 credentials or the selected Parquet file to arbitrary code as an alternative access path.
7. Any credentialed dbt runner must have its own approved target, least-privilege credential exposure and process isolation. Arbitrary sandbox commands do not inherit production profiles. Real target writes are not made safe by filesystem isolation.
8. Mode/target/provider/grant changes revoke current capabilities and cancel affected workers. Wait for actual process/connection ownership release; late results cannot publish. Remote effects may already have committed.
9. No supported backend means **sandbox unavailable**, not host execution. Narrow offline/editor/evidence utilities can remain available without execution access.
10. Trusted-host mode is honestly labeled: host code can modify files outside Apply and access what the account can access. DataPug API checks remain, but they are not a security boundary around arbitrary host code.

A task can run checks repeatedly within its sandbox without publishing each intermediate edit. This is essential to fixing tests. A test needing an unavailable database must be reported as unverified or blocked; do not swap in a fake source or silently accept a no-op run.

## 11. Skills and button-template contract

Use a compact shared catalog rather than one elaborate harness per button:

| Skill / task | Inputs | Completion evidence |
| --- | --- | --- |
| `sql-authoring` | User intent, selected SQL/draft identities, dialect, permitted schema/functions | Query artifact(s), exact change intent, offline/plan/runtime check receipts as authorized. |
| `local-function-authoring` | Function draft/baseline, ordered typed params, user intent | Valid draft fields; save and preview reported separately. |
| `dbt-model-authoring` | Model/create/convert intent, project/folder, examples and permitted metadata | Incremental model/companion changes with correct references and target-specific check status. |
| `dbt-test-authoring` | Requested coverage/count, examples, model inputs, existing tests | Meaningful distinct assertions/fixtures; artifacts retained independently; exact tests executed or explicitly not-run. |
| `dbt-macro-authoring` | Intended macro behavior/path and examples | Reviewed macro/call-site changes plus focused available validation. |
| `dbt-repair` | Exact failed run/node(s), sanitized diagnostics, source/project revisions | Root-cause changes and receipts for the actual failing tests; preserve legitimate failing assertions. |
| `diagnostic-repair` | Selected diagnostic and current draft identity | Corrected relevant code or concrete advice/blocker, without inventing a new target. |
| `dbt-refactor` | Requested move/refactor scope and relevant project evidence | Multi-file edits, downstream impact and validation; no dummy model planning requirement. |
| `dbt-documentation` | Requested scope; explicitly approved metadata or project context | Prose changes distinguished from structural YAML/schema changes; authored text preserved unless requested. |
| `setup-advice` | Target kind, workload, expects-rows only by default | Bounded typed recommendation; wizard applies choices. |
| `page-metadata` | Current query only | Valid title/description; guarded metadata publication, no query edits. |
| `evidence-explanation` | Exact reviewed attachment plus current question | Plain explanation distinguishing observation, hypothesis and unknown; no changes/tools. |
| `synthetic-regression` | Reviewed test/model metadata | Bounded synthetic fixture proposal for review; no real samples or implied test execution. |

A button constructs task input and selects a skill; it does not classify arbitrary user prose into exclusive tool modes. Free chat can combine work naturally. Skills describe useful investigation and verification practices, not transport grammars, hidden approval mechanisms or mandatory field inventories.

## 12. Code replacement map

This is an ownership plan, not a request to delete whole modules indiscriminately. Shared engine/editor/validation services remain.

| Current area | Replace/remove | Retain/extract |
| --- | --- | --- |
| `datapug/ai/client.py` | Custom chat-completions loop, SSE/tool-round orchestration, printed-call recovery and independent model-budget/retry machinery after all callers migrate | Provider compatibility/credential-redaction requirements as runtime adapter contracts; isolated utility limits. |
| `datapug/tui/ai.py` | Provider loop, hand-built repair sequencing, question futures tied only to old schema, fenced final-answer proposal authority | Roster/composer/focus, source/draft identity, host approval/publication, usage views, generation revocation, RPC event adapter. |
| `datapug/ai/context.py` | Model-specific prompt/output multiplexing and regex-only mutation authority | Source-scoped host capabilities, existing read-only guards, local function invariants and safe receipts. |
| `datapug/ai/dbt.py`, `dbt_workflow.py`, `dbt_workflow_contract.py` | Exclusive single/multi-model mode transitions and mandatory model-plan/whole-answer protocols | Reusable source/path/reference validation and advisory impact analysis as needed; contextual skills and typed host input builders. |
| `ai/dbt_run_fix.py`, `ai/problem_fix.py` | Restricted bespoke repair engines and final-fence fallbacks | Failure/diagnostic provenance, input capture, safe advice boundaries and publication guards. |
| `ai/dbt_artifact.py`, `dbt_setup.py`, `dbt_documentation.py` | Separate provider calls/retry paths | Artifact/result validation, deterministic scaffolding/metadata reconciliation and minimal disclosure builders. |
| `ai/sql_completion.py`, `ai/page_details.py`, `ai/evidence.py`, `tui/dreams.py` provider paths | Direct calls into old client | Bounded serializers/decoders, short utility requests, evidence validation and deterministic Dreams storage. |
| `tui/dbt_workflow.py`, `ai/dbt_workflow_run.py`, `tui/chat_dbt_action.py` | Separate model-driven repair controller and keyword execution gating | Exact approved execution planning, target guards, run IDs, verified artifacts and cancellation ownership; connect results back to OMP. |
| `tui/pending_edits.py`, `tui/diff_view.py`, `diff_state.py`, page/function widgets | Dependence on old AIProposal as sole producer | Adapt to sandbox change sets and typed virtual drafts; preserve both review layers, baseline safety and recovery. |
| `tui/settings.py`, `tui/session.py`, `storage.py`, `credentials.py` | Obsolete loop fields and provider-specific effort assumptions | Durable settings/keyring/source namespaces, migration, scope/revision bookkeeping and usage counters. |
| `engine/*`, `sql.py`, completion/index/rename/execution services | No replacement by OMP inference | Keep native SQL, real connections, lexical/advisory boundaries, deterministic dbt plans, locks and limits. |

Add a small RPC/session adapter, sandbox execution service, task/skill registry and host-capability adapter. Do not retain the old harness as a silent runtime fallback. Do not build a second retry/compaction/task scheduler around OMP.

## 13. Storage and migration

1. Version the new settings/session mapping and migrate explicitly with atomic writes and stale-writer protection. Preserve source keys, drafts, functions, history, provider references, remember-off state and usage totals.
2. Keep OMP transcripts/artifacts under DataPug-owned, source-scoped storage. Do not load arbitrary personal OMP sessions or revive a source capability from a session ID alone.
3. Existing conversations remain readable. Import approved visible text/context when the user explicitly continues; do not blindly replay old bespoke tool-call exchanges as if OMP had made them. Existing in-progress states restore as interrupted, not live.
4. Pending proposals/publication journals and post-write review baselines have their own recovery. **Resume AI Review** must remain local review recovery, not a provider request.
5. Provider secrets stay keyring-referenced or session-only. No plaintext migration into OMP auth/config/session files and no credential-command auto-discovery. Explicit Import yolo remains an explicit exception, not startup behavior.
6. Present obsolete round/call settings and incompatible thinking combinations during migration; do not invent equivalent new budgets. Remove obsolete runtime fields after accepted migration, without permanent compatibility aliases.
7. Preserve configured hook ordering but require new dbt-specific target authorization. New sandbox/trust/network grants default safe; old auto-apply or manual task trust does not authorize them.
8. Revoked sharing cannot retract data already sent to a provider. A chat containing now-disallowed context cannot regain eligibility merely through compaction or a new grant generation; start a suitably scoped conversation.
9. Permanent chat deletion includes its OMP artifacts where owned; Dreams receipt deletion remains separate. Storage failures must be reported, never disguised as successful purge.

## 14. Acceptance and verification specification

These are required implementation checks, not claims that tests or live OMP comparisons have already run. Use deterministic offline RPC/provider harnesses and real Textual Pilot surfaces first. Live provider/warehouse tests require authorization and synthetic/isolated context. Compare quality/latency with the same provider/model/effort; no unmeasured superiority claim.

| Scenario | Required observable result |
| --- | --- |
| Paste examples, request 20 tests | Agent can read relevant files, create tests incrementally and produce requested distinct meaningful coverage or identify a concrete missing rule. No giant final fenced batch requirement. |
| One item fails after others succeed | Accepted sandbox artifacts remain; repair touches relevant failing work rather than regenerating the whole answer. Completion count and unverified items are accurate. |
| Existing broken test, cause in upstream model/macro | Agent inspects and edits the cause, reruns exact focused checks on approved target, and reports actual outcome. Missing companion file can be created in scope. |
| A test correctly exposes bad data | Agent identifies data failure and preserves assertion; no deletion, severity downgrade or fixture manipulation merely to get green. |
| Project discovery during tests-only work | Reads remain available; no compulsory model/grain/properties plan or loss of ordinary edits. |
| SQL repair needs more schema evidence | Agent can request permitted metadata and repair; no tool-free repair straitjacket. Revoked/absent grant remains enforced. |
| No database / unknown schema | Offline authoring continues where meaningful; unknown stays unknown; no invented passing execution or fake fallback data source. |
| Several chats running; close/hide/switch tabs | Other requests continue, transcripts/capabilities stay source-local, no busy worker session switch aborts them. |
| Send while running; Cancel; queued/child work | Immediate steering semantics preserved; IDs/generations correct; UI distinguishes yielded from settled. Late host calls cannot publish after revocation. |
| Restart with interrupted task or unresolved AI Review | No provider/tool/SQL request resumes. Drafts/transcripts/review recover independently. |
| RPC form, unsupported form, cancel, disconnect | Questions render with correct values and focus; matching response only; unsupported/cancelled waits resolve, never hang. Approval is not a clarification default. |
| Provider failure/auth/model change or malformed protocol | Safe error, correct retry ownership, preserved valid work, no fallback provider/data leak, no fake completion. Oversized frames handled within negotiated bounds. |
| Sandbox escape attempts | Traversal, symlinks, internal URIs, interpreter/subagent execution, shell hooks and network cannot reach host secrets/files/daemon or bypass approved roots. |
| Sandbox unavailable, limits exceeded, mode switch | No silent host fallback; limits retain progress; explicit trusted opt-out visible; active grants revoked and workers stopped before broader execution. |
| Credentials and data grants | Remember-off persists only in memory; locked keyring blocks missing secrets; no keys in logs/args/config/sandbox. Schema/history/sample scopes remain independent. |
| Host publication after user edit or occupied destination | Refuse stale/overwriting publish; preserve user files/drafts and explain conflict. File/hunk/bundle scopes behave distinctly. |
| Auto-apply and Apply anyway | Only eligible visible/current changes publish; neither authorizes DB execution, saved-function definition or hidden inline insertion. |
| Function draft/apply/save/preview | Apply changes draft only; Save persists only; Run preview saves and executes explicitly; collision/baseline/source guards remain. |
| Manual and automatic inline completion | Exact spans/suffix/quotes/undo; no hidden acceptance; no traffic from caret moves, restore/startup or disabled debounce; no sampled/history context. |
| Page metadata, setup and descriptions | Minimal authorized payload only; invalid output leaves state unchanged; foreground/background cancellation correct; setup Continue no hidden request. |
| Evidence/lineage/Dreams | Offline explain remains offline; attach/preview does not send; evidence-only sends no broader history/tools/rows. Opt-out/forget prevents late resurrection. |
| Live investigation vs dbt rerun | Current rows/fresh SELECT/captures remain explicit bounded host actions; not relabeled as historical snapshot or passing test. |
| dbt hooks/target approval | Configured order preserved; separate DB consent required; source/target/vars/runtime/revision changes revoke. Queued, no-tests, skipped, failed and passed remain distinct. |
| Usage/logs/deletion | No double-counted replay; unreported tokens/cost remain unknown; source totals correct; public diagnostics redacted; failed deletion/save is visible. |
| Native controls and dbt-disabled workspace | Ordinary Run/Save/format/quick fix/Git/UI controls do not invoke AI. Disabled integration does not index/share linked project through DataPug capabilities. |

### Delivery sequence

1. Pin and validate OMP RPC/runtime packaging, isolated configuration and provider compatibility, including custom endpoint/headers and keyring integration.
2. Implement generic sandbox-bound tools plus typed host capabilities; verify containment before advertising sandboxed execution.
3. Replace chat/session/question/event lifecycle while preserving source-local concurrency and review semantics.
4. Connect sandbox and virtual draft changes to publication, hunk review and crash recovery.
5. Migrate action launchers/skills and bounded utilities, including every row above; remove old exclusive workflow/repair paths.
6. Migrate settings/history/usage, update UI descriptions and documentation, and run the scoped acceptance matrix. No dual-harness silent fallback.

A completed migration means all existing AI surfaces use the new backend with their intended disclosure/authority, not merely that ordinary chat can send a prompt to OMP.

## 15. Reference contracts

- [OMP SDK](https://github.com/can1357/oh-my-pi/blob/main/docs/sdk.md): in-process Bun embedding, restricted tool configuration, session events and lifecycle.
- [OMP RPC](https://github.com/can1357/oh-my-pi/blob/main/docs/rpc.md): stdio protocol, rpc-ui forms/approvals, host tools/resources, prompt completion versus session settlement, generated Python client.
- [Existing AI user guide](ai.md), [assistant/settings gesture inventory](test-assistant-gesture-matrix.md), [application action inventory](test-action-inventory.md): supporting current-product references; implementation bindings/handlers take precedence where wording differs.
- [Execution protection](../datapug/tui/destinations.py#L85), [manual task trust](../datapug/tui/command_runner.py#L29), [post-AI hook settings](../datapug/tui/settings.py#L914): existing host boundaries to preserve and clarify.

Upstream references describe the reviewed `main` documentation, not a verified deployed dependency. Implementation must pin a release/commit and verify its actual RPC/tool-isolation contract before relying on these interfaces.
