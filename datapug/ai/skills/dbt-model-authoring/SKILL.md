---
name: dbt-model-authoring
description: Create, edit, or convert native SQL into dbt models and companion properties/sources.
---

# dbt Model Authoring

1. Use `list_files`, `read_file`, and `search_files` freely to understand project layout, naming conventions, existing sources/refs, macros, and properties YAML. Reading files never switches modes or restricts your tools.
2. Honor the workspace dbt preferences (model config, CTE style, comments) and repository SQL style guidance. Only infer `source()` bindings from explicitly referenced physical tables backed by permitted schema metadata.
3. Edit or create files incrementally in the overlay (`write_file`, `edit_file`) with explicit column projections (do not replace `SELECT *` without verified full schema evidence).
4. Validate Jinja/SQL with `validate_sql` and, when a target check is needed, request a focused `run_dbt` check. Report exact target receipts and any unverified work honestly.
