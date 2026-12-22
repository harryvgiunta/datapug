---
name: dbt-test-authoring
description: Author singular data tests, generic YAML data_tests, and dbt unit tests directly in the project.
---

# dbt Test Authoring

1. Inspect the target model, properties YAML, existing tests, and permitted schema metadata first using native `read`/`grep`/`glob` and `inspect_schema`.
2. Author tests directly with `write` and `edit`. Singular SQL tests must return failing rows (not a scalar count) using proper `ref()`/`source()` calls.
3. Produce distinct, meaningful assertions backed by model/schema evidence; never pad duplicate assertions. If a business rule is genuinely unspecified, ask the user via `ask` or note the missing rule.
4. Verify tests with `validate_sql` or focused `dbt test` via `bash`. Never delete, weaken, or manipulate a test to hide a real data-quality failure.
