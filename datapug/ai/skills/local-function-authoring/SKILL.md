---
name: local-function-authoring
description: Draft or refine a DataPug source-scoped reusable local query function (@parameter template).
---

# Local Function Authoring

1. Local DataPug functions are source-scoped reusable query templates (`SELECT`/`WITH`/`VALUES`/`TABLE`) using `@parameter` expression placeholders (plus `:identifier` / `:relation` typed parameter kinds). They are not server-installed routines.
2. Check existing local functions with `list_local_functions` to avoid case-insensitive name collisions and recursion.
3. Validate the body and typed parameters with `validate_sql(sql=..., parameters=...)` and update the draft via `edit_function_draft`.
4. Only invoke `save_local_function` when the user asks to save/persist the function definition. Never claim a function was saved or previewed unless the tool receipt confirms it.
