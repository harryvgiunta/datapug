"""Native PostgreSQL & Parquet AI authoring, HostToolBroker permission boundaries, and local functions."""
from __future__ import annotations

import asyncio
from functools import wraps
import json
from typing import Any

from textual.widgets import TextArea

from datapug.ai.client import AIConfig
from datapug.ai.host_tools import HostToolBroker
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.omp_test_support import (
    ScriptedOmpTransport,
    broker_call,
    finish_chat,
    install_omp,
    script_steps,
    send_chat,
)


def run_async(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@run_async
async def test_host_broker_schema_sample_history_and_permission_boundaries(parquet_source, tmp_path):
    sess = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "broker-perms")
    assert sess.run("SELECT label FROM data WHERE id = 1").ok

    # Schema sharing off -> inspect_schema refused
    sess.update_settings(ai_allow_schema_refreshes=False, ai_allow_sample_data=False)
    refused_schema = await broker_call(sess, "inspect_schema", {})
    assert "error" in refused_schema

    # Schema sharing on -> tables visible (inline columns for small schema + multi-table lookup)
    sess.update_settings(ai_allow_schema_refreshes=True)
    small = await broker_call(sess, "inspect_schema", {})
    assert small["dialect"] == "duckdb"
    assert [c["name"] for c in small["tables"][0]["columns"]] == ["id", "label"]
    schema = await broker_call(sess, "inspect_schema", {"tables": ["data"]})
    assert [c["name"] for c in schema["tables"][0]["columns"]] == ["id", "label"]

    # Sample off -> sample_table refused
    refused_sample = await broker_call(sess, "sample_table", {"table": "data"})
    assert "error" in refused_sample

    # Sample on -> bounded unordered sample returned; invalid column rejected
    sess.update_settings(ai_allow_sample_data=True)
    sample = await broker_call(sess, "sample_table", {"table": "data", "columns": ["id", "label"], "limit": 2})
    assert len(sample["rows"]) == 2
    bad_col = await broker_call(sess, "sample_table", {"table": "data", "columns": ["nonexistent"]})
    assert "error" in bad_col

    # Profile table uses bounded sample only and stays non-exhaustive
    profile = await broker_call(sess, "profile_table", {"table": "data", "columns": ["label"], "limit": 3})
    assert profile["columns"]["label"]["sampled_rows"] <= 3
    assert "non-exhaustive" in profile["note"].lower()

    # Query history off by default -> refused; enabled -> returned
    refused_hist = await broker_call(sess, "read_query_history", {})
    assert "error" in refused_hist
    sess.set_chat_history_access(True)
    hist = await broker_call(sess, "read_query_history", {"query": "label"})
    assert hist["history"] and "SELECT label FROM data" in hist["history"][0]["document"]

    # Tool allowlist gates host tools cleanly
    denied = await broker_call(sess, "inspect_schema", {}, allowed_tools=frozenset({"validate_sql"}))
    assert "error" in denied and "not enabled" in denied["error"].lower()


@run_async
async def test_chat_history_filters_only_newest_ten_and_rechecks_grant(parquet_source, tmp_path):
    sess = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "broker-history")
    assert sess.run("SELECT 'older private label'").ok
    assert sess.run("SELECT 'eleventh private label'").ok
    recent = ["SELECT label FROM data", *(f"SELECT {i}" for i in range(9))]
    for sql in recent:
        assert sess.run(sql).ok

    sess.set_chat_history_access(True)
    broker = HostToolBroker(
        session=sess,
        source=parquet_source,
        source_key=sess.source_key(),
        generation_check=lambda: True,
    )
    result = await broker.execute("all", "read_query_history", {})
    assert [e["document"] for e in json.loads(result.text)["history"]] == recent[::-1]
    matching = await broker.execute("filtered", "read_query_history", {"query": "LABEL"})
    assert [e["document"] for e in json.loads(matching.text)["history"]] == [recent[0]]
    older = await broker.execute("older", "read_query_history", {"query": "private"})
    assert json.loads(older.text)["history"] == []

    # Re-enabling access must not restore an earlier task's revoked grant.
    for enabled in (False, True):
        sess.set_chat_history_access(enabled)
        denied = await broker.execute("stale", "read_query_history", {})
        assert denied.is_error and "history" not in json.loads(denied.text)


@run_async
async def test_host_broker_validate_and_test_query_respect_readonly_and_sample_flags(parquet_source, tmp_path):
    sess = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "broker-sql")
    sess.update_settings(ai_test_queries=True, ai_allow_query_execution=False, ai_allow_sample_data=False)

    # Plan-only validation works without execution
    planned = await broker_call(sess, "validate_sql", {"sql": "SELECT id, label FROM data"})
    assert planned["valid"] is True and planned["prepared"] is True and planned["executed"] is False

    # test_query refused while ai_allow_query_execution=False
    refused = await broker_call(sess, "test_query", {"sql": "SELECT id FROM data"})
    assert refused["executed"] is False

    # Enable read-only execution without sample data -> counts & columns only, NO row values
    sess.update_settings(ai_allow_query_execution=True, ai_allow_sample_data=False)
    checked = await broker_call(sess, "test_query", {"sql": "SELECT id, label FROM data"})
    assert checked["executed"] is True and checked["row_count"] > 0
    assert "rows" not in checked

    # Write statement refused by read-only engine guard
    write_refused = await broker_call(sess, "test_query", {"sql": "CREATE TABLE illegal_write(x INT)"})
    assert write_refused["executed"] is False

    # Enable sample data -> bounded row preview included
    sess.update_settings(ai_allow_sample_data=True)
    with_rows = await broker_call(sess, "test_query", {"sql": "SELECT id, label FROM data ORDER BY id"})
    assert with_rows["executed"] is True and with_rows["rows"][0][0] == 1


@run_async
async def test_function_draft_and_save_require_approval_when_auto_accept_off_and_never_execute(parquet_source, tmp_path):
    save_reply_seen: dict[str, Any] = {}
    approval_ready = asyncio.Event()

    async def fn_turn(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        await transport.call_host_tool("edit_function_draft", {
            "name": "top_labels",
            "parameters": ["lim:expression"],
            "body": "SELECT id, label FROM data LIMIT @lim",
            "description": "Top N records",
            "arguments": "2",
        })
        approval_ready.set()
        res = await transport.call_host_tool("save_local_function", {
            "name": "top_labels",
            "parameters": ["lim:expression"],
            "body": "SELECT id, label FROM data LIMIT @lim",
            "description": "Top N records",
        })
        save_reply_seen.update(res["data"])
        await transport.emit_text("Function processed.")
        await transport.finish_turn(pid, status="completed", settled=True)

    sess = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "fn-save")
    sess.update_settings(ai_auto_accept=False)
    install_omp(sess, fn_turn)
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 50)) as pilot:
        app.action_ai()
        await pilot.pause()
        app.ai_panel.query_one("#ai-input", TextArea).load_text("Save function top_labels")
        app.ai_panel.action_send()
        await asyncio.wait_for(approval_ready.wait(), 3)
        chat = app.ai_panel.chat
        assert chat is not None
        async with asyncio.timeout(3):
            while chat.ui_request is None or not chat.ui_request.approval:
                await pilot.pause(0.02)
        # Explicitly approve saving the function (index 1 = Save function)
        app.ai_panel.query_one("#ai-question-options").highlighted = 1
        app.ai_panel.action_answer_question()
        await finish_chat(app, pilot)
        assert save_reply_seen.get("saved") is True
        assert "top_labels" in sess.fns
        assert not sess.history  # Saving never executes SQL!


@run_async
async def test_edit_current_sql_applies_live_with_single_step_undo_and_never_executes(parquet_source, tmp_path):
    sess = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "live-sql")
    sess.update_settings(ai_auto_accept=True, ai_test_queries=False)
    install_omp(
        sess,
        script_steps(
            [("edit_current_sql", {"sql": "SELECT id, label FROM data ORDER BY id", "description": "Order rows"})],
            reply="Updated query.",
        ),
    )
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 50)) as pilot:
        app.editor.load_text("SELECT 1")
        await send_chat(app, pilot, "Order by id")
        assert app.editor.text == "SELECT id, label FROM data ORDER BY id"
        assert not sess.history
        app.editor.focus()
        await pilot.press("ctrl+z")
        assert app.editor.text == "SELECT 1"


@run_async
async def test_credential_echo_in_omp_output_is_blocked(parquet_source, tmp_path):
    secret = "super-secret-omp-token-999"
    cfg = AIConfig("https://provider.invalid/v1", "test-model", secret)

    async def leaky_turn(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        await transport.emit_text(f"Leaked: {secret}")
        await transport.finish_turn(pid, status="completed", settled=True)

    sess = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "secret-guard")
    install_omp(sess, leaky_turn, config=cfg)
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 50)) as pilot:
        await send_chat(app, pilot, "Answer safely")
        chat = app.ai_panel.chat
        assert chat is not None
        assert chat.status == "error"
        assert secret not in chat.transcript
        assert secret not in chat.status_text
