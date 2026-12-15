---
name: sql-authoring
description: Author, refine, and validate native PostgreSQL, DuckDB Parquet, or Cloudflare D1 SQL queries.
---

# SQL Authoring

1. Use the active SQL and referenced schema supplied in `<datapug-context>`. Only call `inspect_schema` (pass `tables=[...]` for multiple tables) or `list_local_functions` when additional metadata is needed. Never invent tables, columns, or routines when metadata is missing or stale.
2. Write native SQL strictly for the active dialect and server version (never cross-dialect translation; DuckDB local Parquet queries the lazy `data` view; Cloudflare D1 uses SQLite without `LATERAL`, session transactions, temp objects, or `CREATE FUNCTION`).
3. Update the active scratch query tab directly with `edit_current_sql` (which also returns lexical and plan-only validation receipts) or create named tabs with `create_sql_page`.
4. Use `explain_query` or `test_query` when permitted and helpful. Report actual check receipts honestly; never claim execution or server validation that did not run.
