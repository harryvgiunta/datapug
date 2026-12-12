---
name: local-function-authoring
description: Draft or refine a DataPug source-scoped reusable local query function (@parameter template).
---

# Local Function Authoring

1. Local DataPug functions are source-scoped reusable query templates (`SELECT`/`WITH`/`VALUES`/`TABLE`) using `@parameter` expression placeholders (plus `:identifier` / `:relation` typed parameter kinds). They are not server-installed routines.
2. Inspect the current function draft (`read_current_sql`) and existing local functions (`list_local_functions`) to avoid case-insensitive name collisions and recursion.
3. Validate the body and typed parameters with `validate_sql(sql=..., parameters=...)` and stage the draft via `stage_function_draft`. Applying a draft fills form fields only without saving or executing SQL.
4. Only invoke `request_save_function` when the user explicitly asks to save/persist the function definition. Never claim a function was saved or previewed unless the host receipt confirms it.
