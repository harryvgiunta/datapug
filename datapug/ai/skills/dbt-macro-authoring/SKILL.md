---
name: dbt-macro-authoring
description: Create or refine dbt Jinja macros and update call sites directly.
---

# dbt Macro Authoring

1. Read existing macros and callers with `glob`, `grep`, and `read` to preserve naming, signatures, and dialect compatibility.
2. Edit macros and call sites directly via `edit` / `write`.
3. Validate macro syntax and affected models via `validate_sql` or focused `dbt compile` in `bash`. Report unverified macros honestly.
