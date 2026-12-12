---
name: dbt-test-authoring
description: Author singular data tests, generic YAML data_tests, and dbt unit tests incrementally.
---

# dbt Test Authoring

1. Inspect the target model, properties YAML, existing tests, and permitted schema metadata first. Do not require a dummy model plan to write tests.
2. Author tests incrementally using `write_file` and `edit_file` — there is no batch-size or positional-fence cap. Singular SQL tests must return failing rows (not a scalar count) using proper `ref()`/`source()` calls.
3. Produce distinct, meaningful assertions backed by model/schema evidence; never pad duplicate assertions to hit a count. If a business rule is genuinely unspecified, ask the user via `ask` or note the concrete missing rule.
4. Validate tests with `validate_sql` and request focused `run_dbt(command="test", selection=...)` checks when appropriate. Never delete, weaken, or manipulate a test to hide a real data-quality failure.
