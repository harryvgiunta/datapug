"""Cloudflare D1 AI authoring, SQLite EXPLAIN write-guard, and token secrecy."""
from __future__ import annotations

import asyncio
from functools import wraps
import json

from datapug.ai.tasks import TaskEnvelope, build_system_prompt
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.d1_support import API_TOKEN
from tests.omp_test_support import broker_call, install_omp, script_steps, send_chat


def run_async(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@run_async
async def test_d1_prompt_and_host_broker_enforce_sqlite_explain_write_guard(d1_source, d1_harness, tmp_path):
    sess = Session({d1_source.id: d1_source}, data_dir=tmp_path / "d1-ai")
    sess.update_settings(
        ai_allow_schema_refreshes=True,
        ai_test_queries=True,
        ai_allow_query_execution=True,
        ai_allow_sample_data=True,
    )

    prompt = build_system_prompt(
        TaskEnvelope(
            action_id="chat",
            skill="sql-authoring",
            source_key=sess.source_key(),
            dialect=d1_source.dialect,
            server_version=d1_source.server_version,
            connected=True,
        )
    )
    assert "Cloudflare D1 SQLite" in prompt
    assert "LATERAL" in prompt
    assert API_TOKEN not in prompt

    # Schema inspection works and hides token
    table_key = next(iter(d1_source.datasets))
    schema = await broker_call(sess, "inspect_schema", {"table": table_key})
    assert schema["dialect"] == "sqlite"
    assert [c["name"] for c in schema["tables"][0]["columns"]] == ["id", "label"]
    assert API_TOKEN not in json.dumps(schema)

    # Read-only CTE/ORDER BY query passes D1 EXPLAIN guard and returns bounded rows
    read_res = await broker_call(
        sess,
        "test_query",
        {"sql": "WITH r AS (SELECT id, label FROM records) SELECT * FROM r ORDER BY id"},
    )
    assert read_res["executed"] is True and read_res["row_count"] == 3

    # Persistent writes, transactions, temp tables, and ATTACH are strictly rejected!
    for forbidden in (
        "DELETE FROM records",
        "INSERT INTO records(id, label) VALUES (99, 'x')",
        "BEGIN",
        "CREATE TEMP TABLE t(x INT)",
        "ATTACH DATABASE ':memory:' AS extra",
    ):
        res = await broker_call(sess, "test_query", {"sql": forbidden})
        assert res["executed"] is False, f"{forbidden} should have been rejected: {res}"

    # Original 3 rows untouched
    assert d1_harness.connection.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 3


@run_async
async def test_d1_chat_updates_sqlite_query_live_and_never_leaks_d1_token(d1_source, tmp_path):
    sess = Session({d1_source.id: d1_source}, data_dir=tmp_path / "d1-chat")
    sess.update_settings(ai_auto_accept=False)
    transports = install_omp(
        sess,
        script_steps(
            [("edit_current_sql", {"sql": "SELECT id, label FROM records ORDER BY id LIMIT 2"})],
            reply="Updated D1 scratch query.",
        ),
    )
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 50)) as pilot:
        await send_chat(app, pilot, "List first two records")
        assert app.editor.text == "SELECT id, label FROM records ORDER BY id LIMIT 2"
        assert not sess.history  # Live edit never executes SQL
        # Verify D1 token never entered OMP child env or sent RPC frames
        assert all(API_TOKEN not in json.dumps(t.env) for t in transports)
        assert all(API_TOKEN not in json.dumps(t.sent) for t in transports)
