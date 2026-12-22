"""Format SQL reports concrete errors in status and toast notifications instead of failing silently."""
from __future__ import annotations

import asyncio

import pytest
from textual.widgets import Static

from datapug.formatting import DEFAULT_FORMATTING
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_layout import DbtFormatError, dbt_layout_edits
from datapug.tui.session import Session
from datapug.tui.sql_layout import SqlFormatError, format_sql, layout_edits
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select


@pytest.mark.parametrize(("dialect", "sql", "expected"), [
    ("postgres", "SELECT 'secret_unclosed FROM t", "unterminated"),
    ("postgres", "SELECT /* secret_comment FROM t", "unterminated"),
    ("postgres", "SELECT $$secret_dollar FROM t", "unterminated"),
    ("postgres", 'SELECT "secret_ident FROM t', "unterminated"),
    ("postgres", r"SELECT 'secret\' FROM t", "backslash"),
    ("postgres", "SELECT a FROM (SELECT 1", "unclosed '('"),
    ("postgres", "SELECT a FROM t)", "unexpected closing ')'"),
    ("postgres", "SELECT (1] FROM t", "mismatched closing ']'"),
    ("postgres", "SELECT CASE WHEN a = 1 THEN 'secret' FROM t", "unclosed case"),
    ("postgres", "SELECT (CASE WHEN a = 1 THEN 1) FROM t", "unclosed case"),
    ("postgres", "COPY t FROM STDIN;\n1\n\\.\n", "copy"),
    ("postgres", "CREATE FUNCTION f() RETURNS int LANGUAGE SQL BEGIN ATOMIC SELECT 1; SELECT 2; END;", "routine"),
    ("postgres", "ALTER TABLE items ADD COLUMN extra integer;", "not supported"),
    ("sqlite", "SELECT $ns::secret(x) FROM records", "parameter suffix"),
    ("unknown", "SELECT 1", "not supported"),
])
def test_strict_layout_edits_reports_problem_without_echoing_source(dialect, sql, expected):
    with pytest.raises(SqlFormatError) as exc_info:
        list(layout_edits(sql, dialect, 0, len(sql), DEFAULT_FORMATTING, strict=True))
    message = str(exc_info.value)
    assert expected in message.lower()
    assert "secret" not in message.lower()
    if dialect != "unknown":
        assert "line " in message.lower()
    # Non-strict format_sql retains backwards-compatible no-op behavior.
    assert format_sql(sql, dialect) == sql


def test_strict_layout_does_not_emit_partial_edits_before_later_error():
    sql = "select a from t;\nselect (1"
    with pytest.raises(SqlFormatError, match="line 2, column 8"):
        next(layout_edits(sql, "postgres", 0, len(sql), DEFAULT_FORMATTING, strict=True))


def test_strict_dbt_layout_reports_authored_positions_for_sql_and_branch_splits():
    bad_paren = "select a from {{ ref('secret_model') }}\nwhere (a = 1"
    with pytest.raises(DbtFormatError, match="line 2, column 7") as exc_info:
        next(dbt_layout_edits(bad_paren, "postgres", 0, len(bad_paren), DEFAULT_FORMATTING, strict=True))
    assert "secret_model" not in str(exc_info.value)

    split_parens = "select a from {{ ref('base') }}\nwhere (\n    a = 1\n{% if flag %}\n    and b = 2\n{% endif %}\n)"
    with pytest.raises(DbtFormatError, match="split across Jinja") as split_err:
        list(dbt_layout_edits(split_parens, "postgres", 0, len(split_parens), DEFAULT_FORMATTING, strict=True))
    assert "line 2" in str(split_err.value).lower()


def test_format_sql_action_notifies_on_syntax_readonly_and_non_sql(tmp_path, parquet_source):
    root = project(tmp_path)
    put(root, "models/schema.yml", "version: 2\nmodels:\n  - name: base\n")
    put(root, "models/base.sql", "select 1 as id\n")

    async def exercise():
        session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace")
        app = DataPugApp(session)
        notifications: list[tuple[str, str, str]] = []
        original_notify = app.notify

        def record_notify(message, *, title="", severity="information", **kwargs):
            notifications.append((str(title), str(severity), str(message)))
            return original_notify(message, title=title, severity=severity, **kwargs)

        app.notify = record_notify
        async with app.run_test(size=(130, 40)) as pilot:
            editor = app.editor
            editor.focus()

            # 1. Unclosed parenthesis notifies instead of saying "No formatting changes".
            notifications.clear()
            broken = "select a from data where (id = 1"
            editor.load_text(broken)
            await pilot.press("ctrl+shift+f")
            status = str(app.query_one("#status", Static).content)
            assert "unclosed '('" in status.lower() and "line 1, column 26" in status.lower()
            assert editor.text == broken
            assert any(title == "Format SQL" and sev == "warning" and "unclosed '('" in msg.lower()
                       for title, sev, msg in notifications)

            # 2. Diff-locked / read-only editor explains why formatting was blocked.
            notifications.clear()
            editor.load_text("select id from data")
            await pilot.pause()
            editor.set_diff_lock("Review AI edits before editing this buffer.")
            await pilot.press("ctrl+shift+f")
            status = str(app.query_one("#status", Static).content)
            assert "review ai edits" in status.lower()
            assert any(title == "Format SQL" and sev == "warning" and "review ai edits" in msg.lower()
                       for title, sev, msg in notifications)
            editor.set_diff_lock("")

            notifications.clear()
            editor.read_only = True
            await pilot.press("ctrl+shift+f")
            status = str(app.query_one("#status", Static).content)
            assert "read-only" in status.lower()
            assert any(title == "Format SQL" and sev == "warning" and "read-only" in msg.lower()
                       for title, sev, msg in notifications)
            editor.read_only = False

            # 3. Valid SQL formats cleanly without warning notifications.
            notifications.clear()
            await pilot.press("ctrl+shift+f")
            assert editor.text == "select id\nfrom data"
            assert "SQL formatted" in str(app.query_one("#status", Static).content)
            assert not notifications

            # 4. Non-SQL file (YAML) informs the user instead of silently returning.
            tree = await open_home(app, pilot, root)
            await select(tree, pilot, ("file", "models/schema.yml"))
            assert app.editor.file_format == "yaml"
            notifications.clear()
            app.action_format_sql()
            status = str(app.query_one("#status", Static).content)
            assert "only available for sql" in status.lower()
            assert any(title == "Format SQL" and sev == "warning" and "only available for sql" in msg.lower()
                       for title, sev, msg in notifications)

    asyncio.run(exercise())
