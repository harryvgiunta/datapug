"""Fix with AI on Problems diagnostics (OMP-native + ShadowGit) and DbtCreateScreen Add with AI."""
from __future__ import annotations

import asyncio
from functools import wraps

import httpx
from textual.widgets import Input, OptionList, TextArea

from datapug.ai import client
from datapug.diff_state import DiffMode
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtCreateScreen
from datapug.tui.session import Session
from tests.omp_test_support import DEFAULT_TEST_AI, finish_chat, install_omp, script_steps
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put


def run_async(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@run_async
async def test_fix_problem_uses_diagnostic_repair_skill_and_opens_shadow_git_review(tmp_path):
    home = project(tmp_path)
    model_path = "models/orders.sql"
    put(home, model_path, "select * from {{ ref('missing_model') }}\n")
    put(home, "models/raw_orders.sql", "select 1 as id\n")

    sess = Session(data_dir=tmp_path / "prob-fix", dbt_root=home)
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False, ai_auto_accept=False)
    install_omp(
        sess,
        script_steps(
            disk_writes={model_path: "select * from {{ ref('raw_orders') }}\n"},
            reply="Updated ref to existing model raw_orders.",
        ),
        config=None,
    )
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 55)) as pilot:
        app.open_dbt_file(str(home), model_path)
        await feedback_ready(app, pilot)
        app.action_dbt_problems()
        await feedback_ready(app, pilot)
        listing = app.query_one("#dbt-problems-list", OptionList)
        listing.highlighted = next(i for i, option in enumerate(listing.options) if "literal ref()" in str(option.prompt))
        await pilot.press("f")  # An unresolved reference has no exact local edit.
        assert listing.has_focus and "missing_model" in app.editor.text and not sess.history
        await pilot.press("shift+f")
        await finish_chat(app, pilot)
        chat = app.ai_panel.chat
        assert chat is not None and chat.last_turn_paths == (model_path,)
        # Live on disk in unlocked ShadowGit AI_REVIEW when auto_accept=False
        assert "ref('raw_orders')" in (home / model_path).read_text()
        assert "ref('raw_orders')" in app.editor.text
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW and not mgr.is_locked(model_path)
        # Keep transitions cleanly to GIT_DIFF without running SQL
        assert await pilot.click("#diff-bulk")
        assert await pilot.click("#diff-accept-all")
        await pilot.pause(0.2)
        assert mgr.mode == DiffMode.GIT_DIFF
        assert "ref('raw_orders')" in (home / model_path).read_text()
        assert not sess.history


@run_async
async def test_dbt_create_screen_add_with_ai_populates_draft_without_writing(tmp_path, monkeypatch):
    from pathlib import Path
    from datapug_dbt.dbt_create import ArtifactFolder

    home = project(tmp_path)
    put(home, "models/orders.sql", "select 1 as id, 10 as amount\n")
    generated_sql = "select * from {{ ref('orders') }} where amount < 0"

    sess = Session(data_dir=tmp_path / "create-ai", dbt_root=home)
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    monkeypatch.setattr(
        client,
        "create_client",
        lambda _cfg: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: stream_response(completed(f"```sql\n{generated_sql}\n```")))
        ),
    )
    folder = ArtifactFolder("test", Path("tests"))
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 52)) as pilot:
        app.push_screen(DbtCreateScreen(app, str(home), model=False, folder=folder))
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, DbtCreateScreen)
        screen.query_one("#dbt-create-path", Input).value = "orders_nonnegative.sql"
        await pilot.click("#dbt-create-ai")
        await pilot.pause()
        screen.query_one("#dbt-create-prompt", TextArea).load_text("Check that amount is never negative")
        await pilot.click("#dbt-create-generate")
        await app.workers.wait_for_complete()
        await pilot.pause()
        # Draft filled in modal; NO host file written until user clicks Create!
        assert screen.query_one("#dbt-create-body", TextArea).text == generated_sql
        assert screen.query_one("#dbt-create-path", Input).value == "orders_nonnegative.sql"
        assert not (home / "tests" / "orders_nonnegative.sql").exists()
        await pilot.click("#dbt-create-submit")
        await pilot.pause()
        assert (home / "tests" / "orders_nonnegative.sql").read_text() == generated_sql
