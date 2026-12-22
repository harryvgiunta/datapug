"""Fix with AI for failed dbt runs: upstream model/macro repair, bad-data test preservation, and provider guards."""
from __future__ import annotations

import asyncio
from functools import wraps
from typing import Any

from datapug import credentials
from datapug.credentials import CredentialError
from datapug_dbt.dbt_files import file_revision
from datapug_dbt.dbt_run_status import RunFailureItem, RunFixRequest
from datapug.diff_state import DiffMode
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.omp_test_support import (
    DEFAULT_TEST_AI,
    ScriptedOmpTransport,
    finish_chat,
    install_omp,
    script_steps,
)
from tests.test_dbt_exchange import put
from tests.test_execution_destinations import settle, sqlite_project


def run_async(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@run_async
async def test_fix_dbt_run_inspects_upstream_model_and_records_root_cause_fix(tmp_path, sqlite_project):
    model_path = "models/stg_orders.sql"
    test_path = "tests/assert_positive_amount.sql"
    put(sqlite_project, model_path, "select 1 as order_id, -10 as amount\n")
    put(sqlite_project, test_path, "select * from {{ ref('stg_orders') }} where amount < 0\n")

    seen_prompts: list[str] = []

    async def repair_turn(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        seen_prompts.append(str(frame.get("message") or ""))
        # Agent inspects both test and upstream model, fixes upstream model while keeping test intact!
        await transport.emit_native_tool("read", {"path": test_path})
        await transport.emit_native_tool("read", {"path": model_path})
        (sqlite_project / model_path).write_text("select 1 as order_id, abs(-10) as amount\n", encoding="utf-8")
        await transport.emit_native_tool("edit", {"path": model_path})
        await transport.emit_text("Fixed upstream sign bug in stg_orders.sql; preserved the data test.")
        await transport.finish_turn(pid, status="completed", settled=True)

    sess = Session(data_dir=tmp_path / "run-fix", dbt_root=sqlite_project)
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False, ai_auto_accept=False)
    install_omp(sess, repair_turn, config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 55)) as pilot:
        await settle(app, pilot)
        req = RunFixRequest(
            run_id="run-1",
            project=str(sqlite_project),
            label="dbt test",
            target="demo / dev",
            status="failed",
            exit_code=1,
            messages=("Failure in test assert_positive_amount",),
            failures=(
                RunFailureItem(
                    unique_id="test.demo.assert_positive_amount",
                    status="fail",
                    reason="Got 1 result, configured to fail if != 0",
                    path=test_path,
                    row=1,
                    revision=file_revision((sqlite_project / test_path).read_text()),
                ),
            ),
        )
        app._fix_dbt_run(req)
        await finish_chat(app, pilot)
        chat = app.ai_panel.chat
        assert chat is not None and chat.last_turn_paths == (model_path,)
        assert "abs(-10) as amount" in (sqlite_project / model_path).read_text()
        # Pending review lets user Keep or Revert cleanly; data test untouched!
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW and mgr.locked_ai_paths() == {model_path}
        assert await pilot.click("#ai-keep-turn")
        await pilot.pause(0.2)
        assert mgr.mode == DiffMode.GIT_DIFF
        assert "abs(-10) as amount" in (sqlite_project / model_path).read_text()
        # Data test was preserved untouched!
        assert (sqlite_project / test_path).read_text() == "select * from {{ ref('stg_orders') }} where amount < 0\n"


@run_async
async def test_fix_dbt_run_preserves_failing_test_when_root_cause_is_bad_data(tmp_path, sqlite_project):
    test_path = "tests/assert_nonnull_id.sql"
    original_test = "select * from {{ ref('orders') }} where id is null\n"
    put(sqlite_project, test_path, original_test)

    async def inspect_only(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        await transport.emit_native_tool("read", {"path": test_path})
        await transport.emit_text("The test correctly exposed NULL ids in source data. Assertion preserved unchanged.")
        await transport.finish_turn(pid, status="completed", settled=True)

    sess = Session(data_dir=tmp_path / "bad-data", dbt_root=sqlite_project)
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    install_omp(sess, inspect_only, config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 55)) as pilot:
        await settle(app, pilot)
        req = RunFixRequest(
            run_id="run-2",
            project=str(sqlite_project),
            label="dbt test",
            target="demo / dev",
            status="failed",
            exit_code=1,
            messages=("Failure in test assert_nonnull_id",),
            failures=(RunFailureItem("test.demo.assert_nonnull_id", "fail", "Got 3 results", test_path, 1, ""),),
        )
        app._fix_dbt_run(req)
        await finish_chat(app, pilot)
        chat = app.ai_panel.chat
        assert chat is not None
        assert not chat.last_turn_paths  # Did not weaken or delete the test!
        assert (sqlite_project / test_path).read_text() == original_test


@run_async
async def test_fix_dbt_run_blocks_when_provider_missing_or_keyring_locked(tmp_path, sqlite_project, monkeypatch):
    # Missing provider -> never spawns OMP, shows actionable message
    sess = Session(data_dir=tmp_path / "no-prov", dbt_root=sqlite_project)
    sess.omp_transport_factory = lambda *a, **k: (_ for _ in ()).throw(AssertionError("Must not start OMP"))
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 50)) as pilot:
        await settle(app, pilot)
        req = RunFixRequest(
            "run-3",
            str(sqlite_project),
            "dbt test",
            "demo / dev",
            "failed",
            1,
            ("err",),
            (RunFailureItem("test.demo.x", "fail", "err", "tests/x.sql", 1, ""),),
        )
        app._fix_dbt_run(req)
        await pilot.pause()
        assert not app.ai_chats.chats

    # Locked keyring -> blocks before spawning OMP
    configured = Session(data_dir=tmp_path / "locked-prov", dbt_root=sqlite_project)
    configured.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=True)
    monkeypatch.setattr(credentials, "_secure_backend", lambda: (_ for _ in ()).throw(CredentialError("Locked")))
    locked_sess = Session(data_dir=tmp_path / "locked-prov", dbt_root=sqlite_project)
    locked_sess.omp_transport_factory = lambda *a, **k: (_ for _ in ()).throw(AssertionError("Must not start OMP when locked"))
    app2 = DataPugApp(locked_sess)
    async with app2.run_test(size=(140, 50)) as pilot:
        await settle(app2, pilot)
        app2._fix_dbt_run(req)
        await pilot.pause()
        assert not app2.ai_chats.chats
