---
name: dbt-refactor
description: Plan and apply multi-file dbt moves, renames, column propagations, and structural refactors.
---

# dbt Refactor

1. Distinguish a requested physical file move (`move_file`) from a semantic rename/refactor that updates `ref()`, selectors, properties YAML, tests, and downstream models.
2. Search and read both upstream and downstream references (`search_files`, `read_file`) and permitted schema/profiling metadata before editing. Discovery is read-only and never locks you out of ordinary edits.
3. Stage all required file updates incrementally in the overlay, avoiding collisions with occupied destinations and preserving unrelated formatting and comments.
4. Highlight breaking schema/grain/incremental impacts clearly and validate with `validate_sql` or focused `run_dbt` checks.
