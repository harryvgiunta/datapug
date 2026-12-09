# Use the AI assistant and control what it shares

Connect an optional provider, ask about the current page, and decide what DataPug may share, check or save. For suggestions as you type, see [AI completion](completion.md#ai-completion). [User guide](../GUIDE.md)

## Connect a provider

1. Open **Settings → AI providers → Providers**. Select a profile or choose **New provider**.
2. Enter the base URL, including any gateway path and `/v1`, and put the token in **API key**. Use HTTPS for a remote provider. A full `/chat/completions` URL also works.
3. Enter the model ID, or choose **Populate models**. This sends one `GET /models` request to that endpoint with your draft credentials, but no SQL. Choose a model that supports streaming and structured tool calls.
4. Choose whether to **Remember API key and headers in system keyring**, then **Save & use**. The profile becomes active for chat, inline completion, and page details. **Cancel** discards form edits.

| Provider question | What to do |
| --- | --- |
| Does the gateway need custom headers? | Enter one `Name: value` per line in **Request headers**. These values are visible in the form. For a custom `Authorization` header, leave **API key** blank; otherwise DataPug sends a bearer token. |
| Can I use a key for one session? | Leave **Remember** off. With it on, secrets go in the OS keyring; JSON stores only references. If a key is locked or missing, unlock the vault and restart, or re-enter it. |
| Is it safe to switch profiles mid-request? | Switching revokes pending responses and unapplied proposals. **Delete provider** requires confirmation. |

Opening or saving the form does not contact the provider. **Populate models** lists models explicitly; **Auto** token limits can also look up the selected model when you send a chat. Neither lookup sends SQL or follows redirects. Listing a model doesn't guarantee it supports tools: printed tool calls are not executed. **yolo-auto account & billing** opens the provider's site without sending a key or starting a subscription.

## Ask about a page

1. Open your query and press **Ctrl+J**, or open a dbt model and choose **Ask AI**. Check **AI model**, **Current page** and, when shown, **dbt model** in the chat header. A plain query page alone does not target an existing model. Choose **Open model…** for a single-model edit, or request a multi-model workflow with dbt enabled and **Project Home** selected.
2. Ask for the change or explanation you need. For a data question, chat can look up saved functions for this source and check their definitions. For example, a duplicate *count* is different from a list of repeated addresses. Ask for standalone SQL when you don't want a saved function.
3. Review proposed edits in the open query or dbt file. Red `−` lines are removals; green `+` lines are additions. Click **Apply** at a change, or use **Alt+J** to select a change and **Alt+A** to apply it. **Apply All** above the editor accepts the remaining changes in that file only. Preview lines are not part of the draft until applied. Neither action runs SQL.

Function proposals can be reviewed and saved manually without opening the function form. To authorize one immediate workspace function save, send `Save function NAME` as its own message.

### Share just one object

1. Choose **Attach object** in chat to preview a local dbt model, test or column. In an estimated Plan tree, press **A** to preview the selected node instead.
2. Choose **Attach to chat** to stage the displayed metadata locally.
3. Send your question. Only this last step contacts the provider. That turn uses your question and the attachment, without ordinary chat history or tools.

## Choose what chat may share

Ordinary turns send the current page identity and editor text, engine guidance and permitted context to the selected provider. Linked-file excerpts are bounded; a move-only request sends paths, not file contents. Review sensitive SQL and literals before sending.

| Context | What the provider can receive |
| --- | --- |
| Schema and functions | Table names and column counts, followed by typed columns for tables chat looks up. Chat can search the current source's saved functions by name or description and read definitions. |
| Prior SQL from **History** | Off by default. **Settings → AI providers → Allow Query History in Chat** lets a history lookup send excerpts of up to ten prior SQL texts, including literals, for this workspace. Inline completion never receives them. |
| Result samples | **Allow Sample Data** is off by default and separate from history sharing and permission to run read-only checks. Turning samples off does not hide literals in SQL or plans. |

Disabling sharing prevents future disclosures under that permission; it cannot retract data already sent. Saved chats and drafts are [sensitive local state](workspace.md#local-state).

## Check a proposed query

| Setting in **Settings → AI providers** | What DataPug does |
| --- | --- |
| **Test AI Queries** on (default) | Checks the exact final SQL for each proposed query page on its source, expanding saved functions first. By default the database plans with `EXPLAIN` without `ANALYZE`. A pass is not a successful execution. |
| **Run read-only test queries** on | Uses bounded execution instead of just planning. A result sample is sent only with **Allow Sample Data**. An existing setting that explicitly allowed execution keeps that permission. |
| **Test AI Queries** off | Keeps validation offline and disables repairs. Function drafts and inline completions are not run. |

On a lexical, syntax or type error, DataPug sends the check error to the model for up to **two repair attempts**, checking each corrected draft. Repairs cannot call tools or alter pages that passed. A connection or permission error is not a reason to rewrite SQL.

If checks still fail, **Apply anyway** copies the last complete draft to the editor for manual editing; it never runs it. Failed checks never auto-apply. Incomplete or malformed proposals, stale targets and function-save restrictions still block Apply.

PostgreSQL and DuckDB use read-only transactions and refuse a check inside an existing user transaction. D1 inspects the server's `EXPLAIN` bytecode, rejects unsafe or incomplete programs and runs a bounded outer `SELECT` only for execution tests. Checks do not update Results or Run history. **Use a least-privileged database role**: deadlines and row caps do not bound all database work or sandbox privileged functions.

### What a PostgreSQL plan can reveal

With **Test AI Queries** on, chat can inspect a single read-only query with `explain_query`. It expands saved functions and uses fixed `EXPLAIN (FORMAT JSON, ANALYZE FALSE)` options. Multiple statements, mutations, known unsafe functions and caller-supplied `EXPLAIN` or options are refused.

Plans can expose schema details and SQL literals even with samples off; no result rows are sampled. Rows and costs are estimates, not measurements, and PostgreSQL can evaluate immutable functions while planning. Inspection does not change drafts, results, history or run receipts.

The deadline is the configured timeout or 30 seconds, whichever is shorter. Plans over 64,000 characters are withheld, not truncated. The driver can already have buffered the full plan, so this is not a memory or database-work limit.

## Assistant skills

With a provider configured, open a dbt model and choose **Ask AI**. The assistant can [edit a model](../datapug/ai/skills/dbt-edit-model/SKILL.md), [create data tests](../datapug/ai/skills/dbt-create-data-test/SKILL.md) or [add documentation](../datapug/ai/skills/dbt-add-documentation/SKILL.md).

| To do this | Try asking |
| --- | --- |
| Add tests | “Make me 10 tests for this model.” Select each proposed test in chat to review its file. |
| Convert SQL on a query page | With dbt enabled and **Project Home** selected, paste SQL into chat or the editor and ask “Convert this to dbt and add sources based on schema.” SQL and source YAML change together without creating an unrequested model. |
| Create a separate model | Choose **New Model → Add with AI** for an empty chat with no page attached, or ask “Add a new model named `daily_orders` from this query” in an existing conversation. The original page stays unchanged; the new model appears in **Pages** and the file explorer. |
| Move an existing file | “Move `models/file.py` to `models/survey/file.py`,” or, with the model open, “Move this model into `models/survey`.” Review both paths. Moving preserves name and contents; it does not rewrite folder configuration or path selectors. |

For a multi-file proposal, select a filename in chat to review it in the editor. Opening a proposed new file does not create it. Use **Apply All** in the file header for that file, or **Apply all changes** in chat for the remaining bundle. With **Automatically Apply AI Edits** on, DataPug can write the whole proposal without a click. File approval alone never authorizes dbt execution. An occupied new model name or a file changed since review blocks the write.

You can request a new model with `sources.yml` open. A filename mentioned in chat is not a saved file: review and apply the proposed files. The source YAML is not a SQL editor.

**Source files:** When creating a model, DataPug checks its inputs for missing source declarations. A sample query using `people.staff` can produce `{{ source('people', 'staff') }}` and a matching YAML change in the same proposal. Existing declarations and their aliases are reused. An unqualified table alone is not enough to guess its schema. Ask for other project `.yml` or `.yaml` files by name. Private profiles and ignored or generated files aren't available to the YAML tools.

**Model paths:** When you leave the filename open, the assistant sees examples from this project's model folders. With **Allow Schema Refreshes** on, it also sees relevant declared dbt source names and cached table names from the selected database, not rows. For example, if customer reports use `rpt_`, “make a model for the top five customers by revenue” might produce `rpt_top_5_customers_by_revenue.sql`. The proposed path appears in the diff. An explicit name wins: `put it under survey/rehires.sql` selects `models/survey/rehires.sql` with `model-paths: [models]`. An unnamed reply won't create a placeholder file.

**Template checks:** DataPug parses proposed SQL's Jinja before offering Apply. Do not wrap a standalone `{{ ref('orders') }}` or `{{ var('days') }}` in SQL quotes; either quote style *inside* the call is fine. For an intentional SQL string, escape the variable explicitly. This check does not run dbt or establish that the warehouse accepts the SQL.

**New model style:** Open **Settings → DBT preferences** for this workspace. **Model config** inherits project settings by default; enable it to allow an inline `{{ config(...) }}` header. **Inputs**, **Transformations** and **Output** request named CTEs; **Comments** controls headings. These preferences don't edit existing models or change the SQL/dbt switch.

### Run existing dbt models from chat

With dbt enabled and a **Project Home** selected, ask for an action on saved models: “Run this model,” “Build customers and orders,” “Compile the models tagged nightly,” or “Test the whole project.” **Debug** checks the project’s target connection; it does not debug an individual model.

Review the command, selection and destination in chat. Approving queues the job in [**Runs**](dbt-runs.md), where you can see its progress and final result. Cancelling the review starts nothing. **Test AI Queries** must be enabled; **run**, **build** and **test** also require **Run read-only test queries**. The setting by itself does not authorize writes: dbt can execute project macros and hooks, and protected targets remain blocked.

### Build or update several dbt models

With dbt enabled, a **Project Home**, and a connected source, send one request for the whole change. For example:

- “Build the silver layer for customer and usage data from the `raw` schema.”
- “Add `account_tier` and `billing_region` from `raw.customers` through staging, intermediate, `dim_customers` and `fct_usage`, with tests.”
- “Filter internal test accounts out of `stg_usage` and downstream usage models; add `not_null` and `relationships` tests on `customer_id`.”

The assistant first inspects project configuration, model paths, macros, source declarations and the authored dependency graph. **Allow Schema Refreshes** must be enabled for live table/column discovery. Looking up a physical table captures live metadata once for the workflow. If the database is disconnected, the workflow stops with a reconnect instruction rather than planning from stale cached columns; reconnect and send the request again. Bounded profiling additionally requires **Allow Sample Data**; sample uniqueness and enum values are candidates, not proof about the full table. Missing or ambiguous evidence must be resolved rather than guessed.

Before staging changes, chat shows a **Create / Modify** plan with paths, model order, grain, keys, materialization, dependencies and breaking-change warnings. New names are declared in that plan. Existing SQL uses targeted replacements; source and model YAML merges preserve unrelated descriptions, configuration and tests. Intentional column drops or renames must be called out. Incremental output changes need a schema-change warning; DataPug never silently forces a full refresh.

The assistant can submit SQL and properties together in any order. DataPug stages sources first, follows the model dependencies in the plan, then merges properties. A rejected batch changes no drafts; its error identifies the submitted edit to correct. Calculated columns still need documentation, but a YAML `data_type` is optional when its SQL type cannot be established offline. Dates supplied as text must be SQL literals, not bare Jinja substitutions.

Applying a reviewed workflow saves its files. By default that is the last step: no dbt command runs and no verification question appears. To change this, open **Settings → AI providers → Post AI Code Assistance Hooks** and choose the commands in the order you want: `list`, `compile`, `run`, `build`, `test`. Leave the list empty to return to save-only. This preference is saved for future workflows; opening the app or changing the setting never starts a hook.

Hooks wait until the entire bundle is saved, whether applied manually or automatically. DataPug uses a fresh parse to identify the changed models; compilation also includes downstream models when updating existing models. **Test AI Queries** is required. If the list contains `run`, `build` or `test`, **Run read-only test queries** must also be enabled or the whole sequence is skipped. Protected targets remain blocked. Compilation can execute project macros; run and build can write warehouse data, and tests can run project hooks.

The sequence stops at the first failure. A repairable failure can produce up to **three repair rounds**; each repair goes through the usual review or auto-apply before the sequence runs again. Cancellation stops outstanding hooks and repairs. It does not undo saved files or earlier warehouse changes. The chat receipt distinguishes completed checks from those that did not run.

## Manage conversations

1. Press **Ctrl+J** to focus recent tabs. Use arrows to navigate and **Enter** to select. Hover over a tab to see its full title, target and status. You can work on another page while the assistant prepares a proposal.
2. Close a tab with **Delete** or **Ctrl+W**, or press **Esc** to hide Conversations. Closing a tab keeps its draft, history and background request. Closing the last tab for the current target leaves a fresh composer.
3. Reopen a closed chat from **History**. Permanently deleting it cancels its request. Chats stay with their source.

Auto-Apply and a directly requested function save require the chat to be selected, visible and still on its unchanged target. Returning later does not auto-apply a waiting proposal.

## Set reasoning and track usage

Each provider profile has a **Default thinking level** and **Default reasoning effort**. Leave them on **Provider default** to omit those fields, or choose values your model supports. **Reasoning** in a chat overrides or inherits them for subsequent turns in that conversation only. You can also save request limits before configuring an endpoint.

**Max output tokens** is per provider and applies to chat proposals, tool rounds and SQL repairs. Leave it blank or enter `Auto` (the default) to use the selected model's context window from `/v1/models`. If the provider advertises a smaller output maximum, DataPug uses that limit. If no usable limit is available, DataPug omits `max_tokens` and leaves the choice to the provider.

For a manual cap, enter a whole token count or a decimal shortcut such as `50K`, `100k`, `500k` or `1m`, then choose **Save & use**. `1m` requests 1,000,000 tokens without a model lookup. A context window includes the prompt and tool history, so some providers require a lower output cap. **Logs** shows the requested limit; a truncated response is never offered for Apply. DataPug's independent byte limits and the limits on inline completions and small utility requests are unchanged.

Open **Usage** in the assistant or **Settings → AI providers** for this workspace's locally saved chat, completion and utility totals. Requests include tool rounds, repairs and retries; a chat turn is a prompt that reached a request. Accepts count applied proposals, accepted inline edits and applied utility results, not cancelled or discarded responses.

Token totals come from the provider; missing counts are not estimated. Reporting coverage is shown separately for prompt, completion and total tokens. Enable **Request streaming token usage** for compatible providers that require it. OpenAI is asked automatically; older endpoints can leave it off, and any counts supplied are still recorded.
