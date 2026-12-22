---
name: dbt-refactor
description: Plan and apply multi-file dbt moves, renames, column propagations, and structural refactors.
---

# dbt Refactor

1. Search and read both upstream and downstream references (`grep`, `glob`, `read`) and permitted schema metadata before editing.
2. Apply all required file moves/renames and updates (`ref()`, selectors, properties YAML, tests, downstream models) directly using native `edit`, `write`, and `bash`, preserving unrelated formatting and comments.
3. Highlight breaking schema/grain/incremental impacts clearly and validate with `validate_sql` or focused `dbt compile` / `dbt test` via `bash`.
