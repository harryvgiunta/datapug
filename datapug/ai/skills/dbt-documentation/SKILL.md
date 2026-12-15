---
name: dbt-documentation
description: Write or revise dbt model, column, and source documentation in properties YAML.
---

# dbt Documentation

1. Read the relevant model SQL, macros, existing properties YAML, and permitted schema metadata via `read` and `inspect_schema` before writing descriptions.
2. Distinguish prose description edits from structural YAML/schema changes (adding/removing columns or sources). Preserve existing user-authored descriptions unless revision was explicitly requested.
3. Never fabricate business semantics, column meanings, or grain not supported by project code, schema metadata, or user input; mark unknowns clearly or ask via `ask`.
4. Never propose removing columns or sources without complete verified evidence.
