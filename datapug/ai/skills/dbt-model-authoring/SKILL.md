---
name: dbt-model-authoring
description: Create, edit, or convert native SQL into dbt models and companion properties/sources.
---

# dbt Model Authoring

1. Use OMP's native `glob`, `grep`, and `read` tools to understand project layout, naming conventions, existing sources/refs, macros, and properties YAML.
2. Honor the workspace dbt preferences (model config, CTE style, comments) and repository SQL style guidance. Only infer `source()` bindings from explicitly referenced physical tables backed by permitted schema metadata.
3. Edit or create files directly with `edit` / `write` using explicit column projections (do not replace `SELECT *` without verified full schema evidence).
4. Validate Jinja/SQL with `validate_sql` or run focused dbt checks (e.g. `dbt compile` / `dbt run` / `dbt test`) via `bash` using the configured dbt CLI hint. Report exact outcomes honestly.
