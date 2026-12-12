---
name: dbt-macro-authoring
description: Create or refine dbt Jinja macros and update call sites safely.
---

# dbt Macro Authoring

1. Read existing macros and callers (`list_files`, `search_files`, `read_file`) to preserve naming, signatures, and dialect compatibility.
2. Stage macro and call-site changes incrementally via `write_file` / `edit_file` (use `create_only=true` for new files to avoid overwriting occupied destinations).
3. Validate macro syntax and affected models via `validate_sql` and focused `run_dbt(command="compile", ...)` when available. Report unverified macros honestly.
