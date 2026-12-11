---
name: sql-authoring
description: Author, refine, and validate native PostgreSQL, DuckDB Parquet, or Cloudflare D1 SQL queries.
---

# SQL Authoring

1. Inspect the active query with `read_current_sql` and only the permitted schema (`inspect_schema`) or local functions (`list_local_functions`) needed for the request. Never invent tables, columns, or routines when metadata is missing or stale.
2. Write native SQL strictly for the active dialect and server version (never cross-dialect translation; DuckDB local Parquet queries the lazy `data` view; Cloudflare D1 uses SQLite without `LATERAL`, session transactions, temp objects, or `CREATE FUNCTION`).
3. Stage edits with `stage_sql_page` (omit `title` to edit the current page; pass distinct `title` values when creating multiple named query pages).
4. Validate drafts with `validate_sql` (and `explain_query` or `test_query` when permitted and helpful). Report actual check receipts honestly; never claim execution or server validation that did not run.
