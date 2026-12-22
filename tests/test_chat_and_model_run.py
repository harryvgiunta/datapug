"""Chat live edits alongside explicit dbt model runs stay isolated and verified."""
from __future__ import annotations

import asyncio
from functools import wraps

from datapug_dbt import dbt_run
from datapug.diff_state import DiffMode
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.omp_test_support import DEFAULT_TEST_AI, install_omp, script_steps, send_chat
from tests.test_dbt_exchange import put
from tests.test_dbt_run import _event
from tests.test_execution_destinations import settle, sqlite_project


def run_async(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@run_async
async def test_chat_live_edit_and_keep_never_auto_runs_dbt(
    tmp_path, sqlite_project, monkeypatch
):
    put(sqlite_project, "models/orders.sql", "select 1 as id\n")
    runs: list[str] = []

    async def fake_execute(run, args, events):
        runs.append(run.verb)
        _event(events, "MainReportVersion", "A001")
        _event(events, "NodeFinished", "Q025", node_info={"unique_id": "model.demo.orders", "node_status": "success"})
        return 0

    monkeypatch.setattr(dbt_run, "_execute", fake_execute)

    sess = Session(data_dir=tmp_path / "chat-run", dbt_root=sqlite_project)
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False, ai_auto_accept=False)
    install_omp(
        sess,
        script_steps(
            disk_writes={"models/orders.sql": "select 1 as id, 'ok' as status\n"},
            reply="Added status column.",
        ),
        config=None,
    )
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 55)) as pilot:
        await settle(app, pilot)
        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await send_chat(app, pilot, "Add a status column")
        # OMP edited live on disk in unlocked AI_REVIEW; zero automatic dbt runs!
        assert (sqlite_project / "models/orders.sql").read_text() == "select 1 as id, 'ok' as status\n"
        assert app.editor.text == "select 1 as id, 'ok' as status\n"
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW and not mgr.is_locked("models/orders.sql")
        assert runs == []
        # Keeping the AI edit transitions cleanly to GIT_DIFF without invoking dbt
        assert await pilot.click("#ai-keep-turn")
        await pilot.pause(0.2)
        assert mgr.mode == DiffMode.GIT_DIFF
        assert (sqlite_project / "models/orders.sql").read_text() == "select 1 as id, 'ok' as status\n"
        assert runs == []
