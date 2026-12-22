"""End-to-end Textual TUI tests for Unified Shadow-Git Diff Engine, Lineage Impact & dbt Build Selector."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
from time import monotonic

import httpx
import pytest
from textual import events
from textual.widgets import Button, Checkbox, DataTable, Input, Static, TabbedContent, TextArea

from datapug.ai import client
from datapug.diff_state import DiffMode
from datapug.shadow_git import ShadowGit
from datapug.tui import connection
from datapug.tui.app import DataPugApp
from datapug.tui.diff_view import (
    BranchCompareScreen,
    DbtBuildSelectorScreen,
    InitGitScreen,
    LineageDiffPopup,
    OrphanedReviewScreen,
    RevertConflictScreen,
    UnifiedDiffBar,
    UnifiedDiffRenderer,
)
from datapug.tui.session import Session
from datapug.tui.settings import SettingsScreen
from datapug.tui.splash import PugSplash
from tests.omp_test_support import finish_chat, install_omp, script_steps, send_chat
from tests.test_lineage_canvas import choose_view
from tests.test_lineage_diff_and_selector import _git, _make_dbt_repo
from tests.toolbar_support import action_available, choose_action


def _app_for_project(tmp_path: Path, home: Path, *, auto_accept: bool = True) -> DataPugApp:
    session = Session(data_dir=tmp_path / "workspace", dbt_root=home)
    session.update_settings(
        ai=client.AIConfig(base_url="http://localhost:9999/v1", model="test"),
        remember_ai_key=False,
        ai_auto_accept=auto_accept,
    )
    return DataPugApp(session)


def _rendered_lines(editor) -> list[str]:
    return [editor.render_line(y).text for y in range(editor.wrapped_document.height)]


def test_ai_review_unlocked_revert_preserves_human_edits_and_accept_transitions_to_git_diff(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    stg_path = repo / "models" / "staging" / "stg_orders.sql"
    # Make a prior uncommitted human edit before AI runs.
    human_sql = (
        "select\n"
        "  order_id,\n"
        "  amount,\n"
        "  legacy_flag,\n"
        "  'human_tag' as human_note\n"
        "from {{ source('raw', 'orders') }}\n"
    )
    stg_path.write_text(human_sql, encoding="utf-8", newline="\n")
    ai_sql = human_sql.replace("  amount,\n", "  amount * 100 as amount_cents,\n")

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        install_omp(
            app.session,
            script_steps(
                disk_writes={"models/staging/stg_orders.sql": ai_sql},
                reply="Updated amount to amount_cents.",
            ),
            config=None,
        )
        async with app.run_test(size=(155, 55)) as pilot:
            app.open_dbt_file(str(repo), "models/staging/stg_orders.sql")
            await pilot.pause()
            await choose_action(app, pilot, "open-ai")
            composer = app.query_one("#ai-input", TextArea)
            composer.load_text("Convert amount to cents")
            await pilot.click("#ai-send")
            await finish_chat(app, pilot)

            # 1) AI edit entered unlocked AI_REVIEW and rendered previous vs new lines!
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW
            assert app.editor.text == ai_sql
            assert not app.editor.diff_lock_reason
            assert "models/staging/stg_orders.sql" in mgr.locked_ai_paths()
            bar = app.query_one(UnifiedDiffBar)
            assert bar.display
            assert "AI REVIEW" in str(bar.query_one("#diff-mode-badge", Static).content)
            assert "Before AI → working tree" in str(bar.query_one("#diff-mode-badge", Static).content)
            assert "does not stage" in str(bar.query_one("#diff-keep-hint", Static).content)
            rendered = "\n".join(_rendered_lines(app.editor))
            assert "amount," in rendered and "amount_cents" in rendered

            # 2) Follow Up populates AI composer with hunk + prompt context while keeping ai-base fixed!
            base_before = mgr.shadow.ai_base_commit()
            await pilot.click("#diff-follow-up")
            await pilot.pause()
            assert "stg_orders.sql" in composer.text
            assert "amount_cents" in composer.text
            assert mgr.shadow.ai_base_commit() == base_before

            # 3) Accepting transitions immediately to GIT_DIFF,
            #    and shows HEAD..working_tree (including prior human_note + accepted amount_cents)!
            await pilot.click("#diff-accept-hunk")
            await pilot.pause()
            assert mgr.mode == DiffMode.GIT_DIFF
            assert not app.editor.diff_lock_reason
            assert bar.display
            assert "GIT DIFF" in str(bar.query_one("#diff-mode-badge", Static).content)
            git_rendered = "\n".join(_rendered_lines(app.editor))
            assert "human_note" in git_rendered and "amount_cents" in git_rendered

            # Typing works cleanly!
            app.editor.focus()
            app.editor.move_cursor((0, 0))
            await pilot.press("-")
            await pilot.pause()
            assert app.editor.text.startswith("-select")

    asyncio.run(scenario())


def test_revert_hunk_new_file_and_non_git_workspace_in_tui(tmp_path):
    # Plain non-Git dbt project directory (NO .git folder!)
    home = tmp_path / "plain_dbt"
    (home / "models").mkdir(parents=True)
    (home / "dbt_project.yml").write_text("name: plain\nversion: 1.0\nconfig-version: 2\nmodel-paths: [models]\n", encoding="utf-8")
    model = home / "models" / "orders.sql"
    orig_sql = "select 1 as id\n"
    model.write_text(orig_sql, encoding="utf-8", newline="\n")
    deleted_file = home / "models" / "old.sql"
    deleted_file.write_text("select 'restore_me'\n", encoding="utf-8", newline="\n")

    async def scenario():
        app = _app_for_project(tmp_path, home, auto_accept=False)
        async with app.run_test(size=(150, 50)) as pilot:
            app.open_dbt_file(str(home), "models/orders.sql")
            await pilot.pause()
            assert not (home / ".git").exists()

            # Simulate OMP turn modifying orders.sql, creating fresh.sql, and deleting old.sql.
            before = app.diff_controller.begin_omp_turn(str(home))
            model.write_text("select 2 as id\n", encoding="utf-8", newline="\n")
            (home / "models" / "fresh.sql").write_text("select 99\n", encoding="utf-8", newline="\n")
            deleted_file.unlink()
            app.diff_controller.finish_omp_turn(
                str(home), before, turn_id="t1", chat_id="c1", chat_title="Refactor",
                turn_number=1, prompt="AI refactor", auto_apply=False,
            )
            await pilot.pause()

            mgr = app.diff_controller.active_manager()
            assert not (home / ".git").exists()
            assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW and not app.editor.diff_lock_reason

            # Backing out of the group must not change any files or clear pending review.
            assert "3 files" in str(app.query_one("#diff-bulk", Button).label)
            assert await pilot.click("#diff-bulk")
            await pilot.press("escape")
            assert not app.query_one("#diff-bulk-row").display
            assert model.read_text() == "select 2 as id\n" and mgr.mode == DiffMode.AI_REVIEW
            assert await pilot.click("#diff-bulk")
            assert not app.query_one("#diff-bar-row").is_on_screen
            assert await pilot.click("#diff-revert-all")
            await pilot.pause()
            assert app.screen.query_one("#dbt-close").has_focus
            assert "models/fresh.sql" in str(app.screen.query_one("#revert-paths", Static).content)
            await pilot.press("enter")
            assert model.read_text() == "select 2 as id\n" and mgr.mode == DiffMode.AI_REVIEW
            assert (home / "models/fresh.sql").is_file() and not deleted_file.exists()
            assert await pilot.click("#diff-bulk")
            assert await pilot.click("#diff-revert-all")
            assert await pilot.click("#revert-confirm")
            await pilot.pause()
            assert model.read_text(encoding="utf-8") == orig_sql
            assert app.editor.text == orig_sql
            assert not (home / "models" / "fresh.sql").exists()
            assert deleted_file.read_text(encoding="utf-8") == "select 'restore_me'\n"
            assert not mgr.locked_ai_paths()
            assert not (home / ".git").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize('action', ['revert-all', 'revert-hunk'])
def test_external_edit_revert_requires_current_confirmation(tmp_path, action):
    repo = _make_dbt_repo(tmp_path / 'shop')
    name = 'models/staging/stg_orders.sql'
    path = repo / name
    original = path.read_bytes()

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        async with app.run_test(size=(150, 50)) as pilot:
            app.open_dbt_file(str(repo), name)
            await pilot.pause()
            before = app.diff_controller.begin_omp_turn(str(repo))
            path.write_bytes(b'select 2\n')
            app.diff_controller.finish_omp_turn(
                str(repo), before, turn_id='t1', chat_id='c1', chat_title='AI',
                turn_number=1, prompt='edit', auto_apply=False,
            )
            await pilot.pause()
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and name in mgr.locked_ai_paths()
            path.write_bytes(b'select 3\n')
            if action == 'revert-all':
                assert await pilot.click('#diff-bulk')
            assert await pilot.click('#diff-' + action)
            await pilot.pause()
            assert isinstance(app.screen, RevertConflictScreen)
            assert name in str(app.screen.query_one('#revert-conflicts', Static).content)
            assert app.focused is app.screen.query_one('#dbt-close')
            await pilot.press('escape' if action == 'revert-all' else 'enter')
            await pilot.pause()
            assert path.read_bytes() == b'select 3\n' and name in mgr.locked_ai_paths()

            if action == 'revert-all':
                assert await pilot.click('#diff-bulk')
            assert await pilot.click('#diff-' + action)
            await pilot.pause()
            path.write_bytes(b'select 4\n')
            assert await pilot.click('#revert-confirm')
            await pilot.pause()
            assert path.read_bytes() == b'select 4\n' and name in mgr.locked_ai_paths()

            if action == 'revert-all':
                assert await pilot.click('#diff-bulk')
            assert await pilot.click('#diff-' + action)
            await pilot.pause()
            assert await pilot.click('#revert-confirm')
            await pilot.pause()
            assert path.read_bytes() == original and not mgr.locked_ai_paths()
            assert app.editor.text.replace('\r\n', '\n') == path.read_text(encoding='utf-8')

    asyncio.run(scenario())


def test_external_edit_sync_mid_click_still_prompts_revert_and_blocks_keep(tmp_path):
    """Background external-edit refreshes during a click must reach RevertConflictScreen but still reject Keep."""
    repo = _make_dbt_repo(tmp_path / "shop")
    name = "models/staging/stg_orders.sql"
    path = repo / name

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        async with app.run_test(size=(150, 50)) as pilot:
            app.open_dbt_file(str(repo), name)
            await pilot.pause(0.2)
            before = app.diff_controller.begin_omp_turn(str(repo))
            path.write_bytes(b"select 2\n")
            app.diff_controller.finish_omp_turn(
                str(repo), before, turn_id="t1", chat_id="c1", chat_title="AI",
                turn_number=1, prompt="edit", auto_apply=False,
            )
            await pilot.pause(0.2)
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and name in mgr.locked_ai_paths()

            # 1) External edit detected between MouseDown and Click on Revert edit must still open RevertConflictScreen.
            path.write_bytes(b"select 3\n")
            revert_btn = app.query_one("#diff-revert-hunk", Button)
            assert revert_btn.patch is not None and revert_btn.patch.file is not None
            assert not revert_btn.patch.file.externally_modified
            revert_btn.on_mouse_down(events.MouseDown(revert_btn, 0, 0, 0, 0, 1, False, False, False))
            app.diff_controller.sync_editor(check_external=True)
            assert revert_btn.patch.file.externally_modified
            await revert_btn._on_click(events.Click(revert_btn, 0, 0, 0, 0, 1, False, False, False))
            await pilot.pause()
            assert isinstance(app.screen, RevertConflictScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, RevertConflictScreen)

            # 2) External edit refresh keeps #diff-bulk-row open and still reaches RevertConflictScreen when queued before sync.
            assert await pilot.click("#diff-bulk")
            path.write_bytes(b"select 4\n")
            app.diff_controller.sync_editor(check_external=True)
            revert_all = app.query_one("#diff-revert-all", Button)
            assert revert_all.is_on_screen
            path.write_bytes(b"select 5\n")
            revert_all.press()
            app.diff_controller.sync_editor(check_external=True)
            await pilot.pause()
            assert isinstance(app.screen, RevertConflictScreen)
            await pilot.press("escape")
            await pilot.pause()

            # 3) External edit detected between MouseDown and Click on Keep edit must STILL cancel the click.
            path.write_bytes(b"select 6\n")
            keep_btn = app.query_one("#diff-accept-hunk", Button)
            keep_btn.on_mouse_down(events.MouseDown(keep_btn, 0, 0, 0, 0, 1, False, False, False))
            app.diff_controller.sync_editor(check_external=True)
            await keep_btn._on_click(events.Click(keep_btn, 0, 0, 0, 0, 1, False, False, False))
            await pilot.pause()
            assert mgr.mode == DiffMode.AI_REVIEW and name in mgr.locked_ai_paths()
            assert path.read_bytes() == b"select 6\n"

    asyncio.run(scenario())


def test_startup_detects_orphaned_ai_base_and_prompts_recovery(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    data_dir = tmp_path / "workspace"
    # Pre-create an orphaned refs/ide/ai-base from a simulated crash.
    sg = ShadowGit(repo, cache_dir=data_dir / "cache")
    sg.snapshot_before_ai(["models/staging/stg_orders.sql"], prompt="Interrupted AI edit")
    (repo / "models" / "staging" / "stg_orders.sql").write_text("select 999 as crashed\n", encoding="utf-8", newline="\n")
    sg.record_after_ai(["models/staging/stg_orders.sql"])

    async def scenario():
        session = Session(data_dir=data_dir, dbt_root=repo)
        app = DataPugApp(session)
        async with app.run_test(size=(150, 50)) as pilot:
            await pilot.pause(0.3)
            assert isinstance(app.screen, OrphanedReviewScreen)
            await pilot.pause(0.1)
            await pilot.click("#orphan-resume")
            await pilot.pause()
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW
            assert not app.editor.diff_lock_reason
            assert "models/staging/stg_orders.sql" in mgr.locked_ai_paths()
            assert app._dbt_file["path"] == "models/staging/stg_orders.sql"

    asyncio.run(scenario())


@pytest.mark.parametrize("delete", ["model", "folder", "outside"])
def test_deleting_ai_edited_model_restores_git_diff_and_stays_deleted(tmp_path, delete):
    repo = _make_dbt_repo(tmp_path / "shop")
    model = "models/staging/stg_orders.sql"
    neighbor = "models/marts/dim_rollup.sql"
    (repo / neighbor).write_bytes(b"select 45 as human_change\n")

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        async with app.run_test(size=(155, 55)) as pilot:
            app.open_dbt_file(str(repo), neighbor)
            await pilot.pause()
            before = app.diff_controller.begin_omp_turn(str(repo))
            (repo / model).write_bytes(b"select 2 as ai_edit\n")
            app.diff_controller.finish_omp_turn(
                str(repo), before, turn_id="t1", chat_id="c1", chat_title="AI",
                turn_number=1, prompt="edit model", auto_apply=False,
            )
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and model in mgr.locked_ai_paths()
            if delete == "outside":
                return
            if delete == "model":
                app.open_dbt_file(str(repo), model)
                await pilot.pause()
                assert not app.editor.diff_lock_reason
                await choose_action(app, pilot, "dbt-delete-model")
                await pilot.press("escape")
                assert (repo / model).exists() and model in mgr.locked_ai_paths()
                await choose_action(app, pilot, "dbt-delete-model")
            else:
                # Folder deletion also covers reviewed paths without open Pages.
                app.action_dbt_delete_folder("models/staging")
                await pilot.pause()
            assert await pilot.click("#dbt-delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not (repo / model).exists() and not mgr.locked_ai_paths()
            assert mgr.mode == DiffMode.GIT_DIFF and not app.editor.diff_lock_reason
            assert app._dbt_file["path"] == neighbor
            assert app.query_one("#diff-revert-git-hunk", Button).is_on_screen

    async def restart():
        await scenario()
        if delete == "outside":
            (repo / model).unlink()
        app = _app_for_project(tmp_path, repo)
        async with app.run_test(size=(155, 55)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not isinstance(app.screen, OrphanedReviewScreen)
            assert app._dbt_file["path"] == neighbor and not (repo / model).exists()
            assert app.query_one("#diff-revert-git-hunk", Button).is_on_screen
            assert app.editor._inline_diff and 0 in app.editor._inline_diff.added

    asyncio.run(restart())


def test_resume_actual_ai_deletion_shows_removed_lines_and_reverts(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    name = "models/staging/stg_legacy.sql"
    path = repo / name
    original = path.read_bytes()
    shadow = ShadowGit(repo, cache_dir=tmp_path / "workspace" / "cache")
    shadow.snapshot_before_ai([name])
    path.unlink()
    shadow.record_after_ai([name])

    async def scenario():
        app = _app_for_project(tmp_path, repo)
        async with app.run_test(size=(150, 50)) as pilot:
            await pilot.pause()
            assert await pilot.click("#orphan-resume")
            await pilot.pause()
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and name in mgr.locked_ai_paths()
            assert not path.exists() and not app.editor.text
            assert "old_id" in "\n".join(_rendered_lines(app.editor))
            assert await pilot.click("#diff-revert-hunk")
            assert not path.exists() and name in mgr.locked_ai_paths()
            assert await pilot.click("#revert-confirm")
            await pilot.pause()
            assert path.read_bytes() == original and not mgr.locked_ai_paths()

    asyncio.run(scenario())


@pytest.mark.parametrize("opening", [True, False], ids=["splash", "direct"])
def test_one_resume_click_survives_saved_source_reconnect(tmp_path, sources, monkeypatch, opening):
    repo = _make_dbt_repo(tmp_path / "shop")
    model = "models/staging/stg_orders.sql"
    yaml_file = "models/staging/sources.yml"
    updated = (repo / model).read_text().replace("  amount,", "  amount * 100 as amount_cents,")
    original_yaml = (repo / yaml_file).read_text(encoding="utf-8", newline="")
    monkeypatch.setattr(PugSplash, "DURATION", 60)

    async def scenario():
        saved = Session(sources)
        saved.update_settings(entry_screen=opening, ai_auto_accept=False)
        install_omp(saved, script_steps(disk_writes={model: updated}, reply="Updated orders."))
        previous = DataPugApp(saved)
        async with previous.run_test(size=(158, 55)) as pilot:
            assert previous.set_dbt_enabled(True)
            assert previous.set_dbt_project_dir(str(repo))
            previous.open_dbt_file(str(repo), model)
            await send_chat(previous, pilot, "Update orders")
            await pilot.pause()
            previous.open_dbt_file(str(repo), yaml_file)
            await pilot.pause()
            assert (repo / model).read_text() == updated

        # Hold the real saved-source reconnect across the click. Its progress
        # must not displace Resume or vanish when the dialog is dismissed.
        release = asyncio.Event()
        build_connection = connection.build_connection

        async def delayed(build, *, timeout):
            await release.wait()
            return await build_connection(build, timeout=timeout)

        monkeypatch.setattr(connection, "build_connection", delayed)
        app = DataPugApp(Session(), show_opening=True)
        async with app.run_test(size=(158, 55)) as pilot:
            await pilot.pause()
            if opening:
                assert not isinstance(app.screen, OrphanedReviewScreen)
                await pilot.press("escape")
                await pilot.pause()
            assert isinstance(app.screen, OrphanedReviewScreen)
            assert not app.screen.query(connection.ConnectionProgress)
            assert app._dbt_file["path"] == yaml_file and not app.session.source_connected()
            # Pilot.click bypasses App.on_event, where opening gestures are consumed.
            x, y = app.screen.query_one("#orphan-resume", Button).content_region.offset
            for event in (events.MouseDown, events.MouseUp):
                app.post_message(event(None, x + 1, y, 0, 0, 1, False, False, False))
            await pilot.pause()
            mgr = app.diff_controller.active_manager()
            assert not isinstance(app.screen, OrphanedReviewScreen)
            assert app._dbt_file["path"] == model and mgr is not None and model in mgr.locked_ai_paths()
            assert app.query_one("#diff-accept-hunk", Button).is_on_screen
            assert "amount_cents" in "\n".join(_rendered_lines(app.editor))
            release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.session.source_connected() and model in mgr.locked_ai_paths()
            assert app.query_one("#diff-revert-hunk", Button).is_on_screen
            assert (repo / yaml_file).read_text(encoding="utf-8", newline="") == original_yaml and not app.session.history

    asyncio.run(scenario())


def test_branch_compare_lineage_impact_view_and_dbt_build_selector_tui(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    _git(repo, "checkout", "-b", "pr-audit")
    (repo / "models" / "staging" / "stg_orders.sql").write_text(
        "select\n  order_id,\n  amount\nfrom {{ source('raw', 'orders') }}\n",
        encoding="utf-8",
    )
    (repo / "models" / "staging" / "sources.yml").write_text(
        (repo / "models" / "staging" / "sources.yml")
        .read_text(encoding="utf-8")
        .replace("identifier: raw_payments", "identifier: raw_payments_v2"),
        encoding="utf-8",
    )
    (repo / "models" / "staging" / "stg_legacy.sql").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "pr audit changes")
    _git(repo, "checkout", "main")
    # Dirty working tree edit that must remain untouched during BRANCH_COMPARE!
    dirty_marker = "select 'local_uncommitted_change'\n"
    (repo / "models" / "marts" / "dim_rollup.sql").write_text(dirty_marker, encoding="utf-8")

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        async with app.run_test(size=(155, 55)) as pilot:
            app.open_dbt_file(str(repo), "models/staging/stg_orders.sql")
            await pilot.pause(0.3)
            app.lineage.open_graph()
            await pilot.pause(0.35)
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)

            # Open Branch Compare from Lineage's View menu.
            await choose_view(app, pilot, "compare")
            await pilot.pause()
            assert isinstance(app.screen, BranchCompareScreen)
            app.screen.query_one("#compare-base", Input).value = "main"
            app.screen.query_one("#compare-target", Input).value = "pr-audit"
            await pilot.click("#compare-submit")
            await pilot.pause()

            # Badge clearly shows compared refs & impact counts, and working tree is untouched!
            badge = app.query_one("#lineage-diff-badge", Static)
            assert badge.display
            assert "BRANCH COMPARE" in str(badge.content)
            assert "main...pr-audit" in str(badge.content)
            assert (repo / "models" / "marts" / "dim_rollup.sql").read_text(encoding="utf-8") == dirty_marker

            # Inspect modified node stg_orders -> unified inline diff + column diffs + source diffs!
            stg_key = next(k for k, n in app.lineage.graph.nodes.items() if n.display_name == "stg_orders")
            app.lineage.inspect_node_diff(stg_key)
            await pilot.pause()
            popup = app.query_one(LineageDiffPopup)
            assert popup.display
            diff_text = str(popup.query_one("#unified-diff-content", Static).content)
            assert "legacy_flag" in diff_text and "stg_orders.sql" in diff_text

            # Column table flags removed legacy_flag as BREAKING!
            col_table = popup.query_one("#lineage-diff-columns-table", DataTable)
            assert col_table.row_count >= 1
            col_rows = [tuple(str(cell) for cell in col_table.get_row_at(r)) for r in range(col_table.row_count)]
            assert any("legacy_flag" in row[0] and "BREAKING" in row[4] for row in col_rows)

            # Sources & Impact tab lists modified source raw.payments and deleted stg_legacy!
            impact_body = str(popup.query_one("#lineage-diff-impact-body", Static).content)
            assert "raw.payments" in impact_body and "stg_legacy" in impact_body
            await pilot.press('escape')
            await pilot.pause()
            assert not popup.display and app.lineage.visible and app.lineage.canvas.view.has_focus

            # One-click dbt Build Selector modal!
            await pilot.click("#lineage-build-selector")
            await pilot.pause()
            assert isinstance(app.screen, DbtBuildSelectorScreen)
            cmd = str(app.screen.query_one("#selector-command", Static).content)
            assert "dbt build --select" in cmd
            assert "stg_orders+" in cmd
            assert "source:raw.payments+" in cmd
            assert "fct_legacy_report+" in cmd
            assert "stg_legacy" not in cmd

            # Toggle scope to Changed only and enable --defer --state!
            await pilot.click("#scope-changed")
            app.screen.query_one("#selector-state-path", Input).value = "baseline_state"
            app.screen.query_one("#selector-defer", Checkbox).value = True
            await pilot.pause()
            cmd_changed = str(app.screen.query_one("#selector-command", Static).content)
            assert "--defer --state baseline_state" in cmd_changed
            assert "stg_orders" in cmd_changed and "stg_orders+" not in cmd_changed

            # Copy command puts it in clipboard!
            await pilot.click("#selector-copy")
            await pilot.pause()
            assert app.clipboard == cmd_changed
            await pilot.click("#selector-close")
            await pilot.pause()

    asyncio.run(scenario())


def test_manual_edit_automatically_marks_model_in_lineage_and_shows_git_diffs_in_file(tmp_path):
    """Editing a file in a Git repo must automatically indicate the changed model in Lineage
    and display Git diffs (HEAD -> working tree) right inside the file without manual toggles."""
    repo = _make_dbt_repo(tmp_path / "shop")

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        async with app.run_test(size=(155, 55)) as pilot:
            app.open_dbt_file(str(repo), "models/staging/stg_orders.sql")
            await pilot.pause(0.3)
            # Clean repo initially: no diff bar.
            bar = app.query_one(UnifiedDiffBar)
            assert not bar.display

            # Open Lineage view and spawn the in-graph Edit window on stg_orders.
            app.lineage.open_graph()
            await pilot.pause(0.35)
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)
            stg_key = next(k for k, n in app.lineage.graph.nodes.items() if n.display_name == "stg_orders")
            app.lineage.edit_node(stg_key)
            await pilot.pause(0.2)

            # Manually edit the model (drop legacy_flag -> add net_amount).
            edited = (
                "select\n"
                "  order_id,\n"
                "  amount,\n"
                "  amount * 0.9 as net_amount\n"
                "from {{ source('raw', 'orders') }}\n"
            )
            app.editor.load_text(edited)
            await pilot.pause(0.45)
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)

            # 1) Git diffs MUST automatically appear inside the file (red previous line + green new line)!
            assert bar.display
            assert "GIT DIFF" in str(bar.query_one("#diff-mode-badge", Static).content)
            rendered_editor = "\n".join(_rendered_lines(app.editor))
            assert "legacy_flag" in rendered_editor and "net_amount" in rendered_editor
            assert "−" in rendered_editor and "+" in rendered_editor

            # 2) Close the floating in-graph editor and verify Lineage View indicates the changed model
            #    AND downstream impacted models automatically!
            app.lineage.close_graph_editor()
            await pilot.pause(0.3)
            badge = app.query_one("#lineage-diff-badge", Static)
            assert badge.display
            assert "GIT DIFF" in str(badge.content)
            assert "modified" in str(badge.content)
            report = app.lineage.impact_report
            assert report is not None
            assert report.impact_for(stg_key).status.value == "modified"
            fct_key = next(k for k, n in app.lineage.graph.nodes.items() if n.display_name == "fct_revenue")
            assert report.impact_for(fct_key).status.value == "downstream_impacted"
            # Verify the rendered Lineage Canvas frame visually shows MODIFIED / [~] and IMPACTED / [!]!
            frame = app.export_screenshot().replace("&#160;", " ")
            assert "MODIFIED" in frame or "[~]" in frame
            assert "IMPACTED" in frame or "[!]" in frame

            # 3) "Show" read-only viewer in Lineage ALSO displays the Git diff lines!
            app.lineage.show_node(stg_key)
            await pilot.pause(0.2)
            show_viewer = app.query_one("#lineage-show-code")
            show_rendered = "\n".join(_rendered_lines(show_viewer))
            assert "legacy_flag" in show_rendered and "net_amount" in show_rendered
            assert await pilot.click('#lineage-show-diffs')
            popup = app.query_one(LineageDiffPopup)
            assert popup.is_on_screen and popup.node_key == stg_key and popup.has_focus
            diff_text = str(popup.query_one('#unified-diff-content', Static).content)
            assert 'legacy_flag' in diff_text and 'net_amount' in diff_text

            # A nested modal closes first, then Diffs returns to Show, then to the graph.
            assert await pilot.click('#lineage-diff-build')
            assert isinstance(app.screen, DbtBuildSelectorScreen)
            await pilot.press('escape')
            assert not app._modal_open() and popup.display and app.lineage.visible
            assert await pilot.click('#lineage-dag', offset=(0, 0))
            assert app.lineage.canvas.view.has_focus and popup.display and app.lineage.code_popup.display
            await pilot.press('escape')
            assert not popup.display and app.lineage.code_popup.display and show_viewer.has_focus
            await pilot.press('escape')
            assert not app.lineage.code_popup.display and app.lineage.visible and app.lineage.canvas.view.has_focus

            # 4) Revert Git Hunk restores HEAD and clears the diff + Lineage modified badge!
            app.lineage.edit_node(stg_key)
            await pilot.pause(0.3)
            await pilot.click("#diff-revert-git-hunk")
            await pilot.pause(0.3)
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)
            assert "legacy_flag" in app.editor.text and "net_amount" not in app.editor.text
            assert not bar.display

    asyncio.run(scenario())


def test_non_git_project_manual_edit_shows_shadow_diffs_and_lineage_indicators_without_dot_git(tmp_path):
    """Non-Git dbt projects must still show live diffs in-file and modified/impacted badges in
    Lineage via the invisible shadow repo without creating a .git directory, and inform the user."""
    home = tmp_path / "analytics_no_git"
    (home / "models" / "staging").mkdir(parents=True)
    (home / "models" / "marts").mkdir(parents=True)
    (home / "dbt_project.yml").write_text(
        "name: analytics\nversion: 1.0\nconfig-version: 2\nmodel-paths: [models]\n",
        encoding="utf-8",
        newline="\n",
    )
    (home / "models" / "staging" / "stg_orders.sql").write_text(
        "select\n  order_id,\n  amount\nfrom raw_orders\n",
        encoding="utf-8",
        newline="\n",
    )
    (home / "models" / "marts" / "fct_orders.sql").write_text(
        "select order_id, amount from {{ ref('stg_orders') }}\n",
        encoding="utf-8",
        newline="\n",
    )

    async def scenario():
        app = _app_for_project(tmp_path, home, auto_accept=False)
        async with app.run_test(size=(155, 55)) as pilot:
            app.open_dbt_file(str(home), "models/staging/stg_orders.sql")
            await pilot.pause(0.3)
            await app.workers.wait_for_complete()
            assert not (home / ".git").exists()

            app.lineage.open_graph()
            await pilot.pause(0.35)
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)
            stg_key = next(k for k, n in app.lineage.graph.nodes.items() if n.display_name == "stg_orders")
            fct_key = next(k for k, n in app.lineage.graph.nodes.items() if n.display_name == "fct_orders")

            # Clicking Compare in a non-Git project informs the user and offers opt-in Initialize Git!
            await choose_view(app, pilot, "compare")
            await pilot.pause()
            assert "No Git repository" in str(app.query_one("#status", Static).content)
            assert isinstance(app.screen, InitGitScreen)
            # Declining keeps the folder Git-free and preserves Shadow Diff mode.
            await pilot.click("#init-git-cancel")
            await pilot.pause()
            assert not (home / ".git").exists()

            # Edit model inside Lineage -> shadow diffs show immediately in-file AND in Lineage!
            app.lineage.edit_node(stg_key)
            await pilot.pause(0.2)
            app.editor.load_text("select\n  order_id,\n  amount * 2 as doubled_amount\nfrom raw_orders\n")
            await pilot.pause(0.45)
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)

            bar = app.query_one(UnifiedDiffBar)
            assert bar.display
            assert "no .git" in str(bar.query_one("#diff-mode-badge", Static).content)
            assert bar.query_one("#diff-init-git").display
            rendered = "\n".join(_rendered_lines(app.editor))
            assert "amount" in rendered and "doubled_amount" in rendered
            assert "−" in rendered and "+" in rendered

            app.lineage.close_graph_editor()
            await pilot.pause(0.3)
            badge = app.query_one("#lineage-diff-badge", Static)
            assert badge.display and "no .git" in str(badge.content)
            assert app.query_one("#lineage-init-git").display
            report = app.lineage.impact_report
            assert report is not None
            assert report.impact_for(stg_key).status.value == "modified"
            assert report.impact_for(fct_key).status.value == "downstream_impacted"
            assert not (home / ".git").exists()

            # Reset Baseline checkpoints current edits in the invisible shadow repo and clears diffs.
            app.lineage.edit_node(stg_key)
            await pilot.pause(0.2)
            await pilot.click("#diff-reset-baseline")
            await pilot.pause(0.3)
            assert not bar.display
            assert not (home / ".git").exists()

    asyncio.run(scenario())


def test_initialize_git_opt_in_upgrades_non_git_project_to_first_class_git(tmp_path):
    """Opting into Initialize Git initializes .git + .gitignore + initial commit, enables the
    footer Git status badge, switches to native GIT DIFF, and unlocks Branch Compare."""
    home = tmp_path / "analytics_plain"
    (home / "models" / "staging").mkdir(parents=True)
    (home / "models" / "marts").mkdir(parents=True)
    (home / "dbt_project.yml").write_text(
        "name: analytics\nversion: 1.0\nconfig-version: 2\nmodel-paths: [models]\n",
        encoding="utf-8",
        newline="\n",
    )
    (home / "models" / "staging" / "stg_orders.sql").write_text(
        "select\n  order_id,\n  amount\nfrom raw_orders\n",
        encoding="utf-8",
        newline="\n",
    )
    (home / "models" / "marts" / "fct_orders.sql").write_text(
        "select order_id, amount from {{ ref('stg_orders') }}\n",
        encoding="utf-8",
        newline="\n",
    )

    async def scenario():
        app = _app_for_project(tmp_path, home, auto_accept=False)
        async with app.run_test(size=(155, 55)) as pilot:
            app.open_dbt_file(str(home), "models/staging/stg_orders.sql")
            await pilot.pause(0.3)
            await app.workers.wait_for_complete()
            assert not (home / ".git").exists()
            assert not app.query_one("#git-status", Button).display
            assert await action_available(app, pilot, "dbt-init-git")

            # Choose Initialize Git from the Actions menu -> confirm in InitGitScreen.
            await choose_action(app, pilot, "dbt-init-git")
            await pilot.pause()
            assert isinstance(app.screen, InitGitScreen)
            await pilot.click("#init-git-confirm")
            await pilot.pause(0.3)
            await app.workers.wait_for_complete()
            await pilot.pause(0.3)

            # Real Git repo initialized cleanly with .gitignore and initial commit!
            assert not isinstance(app.screen, InitGitScreen)
            assert (home / ".git").exists()
            assert (home / ".gitignore").is_file()
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and mgr.is_real_git
            assert mgr.shadow.head_commit() is not None
            assert not await action_available(app, pilot, "dbt-init-git")

            # Footer Git badge lights up showing the initialized branch.
            await app.git_badge.wait_for_refresh()
            git_badge = app.query_one("#git-status", Button)
            assert git_badge.display
            assert "main" in str(git_badge.label)

            # Subsequent edits use native GIT DIFF (HEAD -> working tree) without "no .git" badge!
            app.editor.load_text("select\n  order_id,\n  amount * 3 as tripled\nfrom raw_orders\n")
            await pilot.pause(0.45)
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)
            bar = app.query_one(UnifiedDiffBar)
            assert bar.display
            badge_text = str(bar.query_one("#diff-mode-badge", Static).content)
            assert "GIT DIFF" in badge_text and "no .git" not in badge_text
            assert not bar.query_one("#diff-init-git").display

            # Branch Compare is now unlocked!
            app.diff_controller.open_branch_compare()
            await pilot.pause()
            assert isinstance(app.screen, BranchCompareScreen)
            await pilot.press("escape")

    asyncio.run(scenario())


def test_missing_git_executable_notifies_user_clearly(tmp_path, monkeypatch):
    import datapug.shadow_git as shadow_git_mod

    monkeypatch.setattr(shadow_git_mod.shutil, "which", lambda cmd: None)
    home = tmp_path / "analytics"
    (home / "models").mkdir(parents=True)
    (home / "dbt_project.yml").write_text("name: analytics\nversion: 1.0\nconfig-version: 2\n", encoding="utf-8")
    (home / "models" / "stg.sql").write_text("select 1\n", encoding="utf-8")

    async def scenario():
        app = _app_for_project(tmp_path, home, auto_accept=False)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.3)
            status = str(app.query_one("#status", Static).content)
            assert "Git is not installed" in status

            # Attempting Initialize Git catches the missing-Git error and surfaces it right back to the user.
            app.diff_controller.open_init_git()
            await pilot.pause()
            assert isinstance(app.screen, InitGitScreen)
            await pilot.click("#init-git-confirm")
            await pilot.pause(0.2)
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)
            assert isinstance(app.screen, InitGitScreen)
            err = app.screen.query_one("#init-git-error", Static)
            assert err.display
            assert "Git is not installed" in str(err.content)
            assert not (home / ".git").exists()
            await pilot.click("#init-git-cancel")

    asyncio.run(scenario())


def test_git_diff_debounces_while_typing_like_problems(tmp_path):
    """Typing a burst of keystrokes must not recompute/apply inline git diffs per keystroke."""
    from datapug_dbt.tui import dbt_authoring

    repo = _make_dbt_repo(tmp_path / "shop")

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        async with app.run_test(size=(140, 40)) as pilot:
            assert app.diff_controller._DRAFT_DIFF_DELAY == dbt_authoring._DELAY
            # Give busy CI runners generous headroom without weakening debounce behavior:
            # pilot.pause(0) drains messages without wait_for_idle's up-to-1s CPU spin.
            debounce_delay = 0.6
            app.diff_controller._DRAFT_DIFF_DELAY = debounce_delay
            app.open_dbt_file(str(repo), "models/staging/stg_orders.sql")
            await pilot.pause(0.35)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)

            mgr = app.diff_controller.active_manager()
            assert mgr is not None
            calls = []
            called_at = []
            orig_update = mgr.update_live_draft

            def counted_update(path, live_text, head_text):
                called_at.append(monotonic())
                calls.append(live_text)
                return orig_update(path, live_text, head_text)

            mgr.update_live_draft = counted_update

            editor = app.editor
            editor.focus()
            editor.move_cursor((0, 0))

            async def drain_to_app(min_seq: int) -> None:
                # pilot.pause(0) drains one hop without wait_for_idle's up-to-1s CPU spin;
                # TextArea.Changed bubbles from editor up to app across widget hops.
                for _ in range(10):
                    await pilot.pause(0)
                    if app.diff_controller._draft_timer_seq >= min_seq:
                        return

            # Type a burst of characters without pausing past the debounce window.
            prev_seq = app.diff_controller._draft_timer_seq
            for ch in ("-", "-", " ", "n", "o", "t", "e"):
                editor._replace_via_keyboard(ch, editor.cursor_location, editor.cursor_location)
                await drain_to_app(prev_seq + 1)
                assert calls == []
                assert editor._inline_diff is None
                assert app.diff_controller._draft_timer is not None
                assert app.diff_controller._draft_timer_seq > prev_seq
                prev_seq = app.diff_controller._draft_timer_seq

            # Simulate an expiring timer callback racing ahead of a newer synchronous edit's
            # TextArea.Changed message: the stale expected_rev must defer instead of computing early.
            stale_seq = app.diff_controller._draft_timer_seq
            stale_rev = editor.draft_revision
            last_edit_at = monotonic()
            editor._replace_via_keyboard("!", editor.cursor_location, editor.cursor_location)
            app.diff_controller._start_draft_refresh(stale_seq, expected_rev=stale_rev)
            assert app.diff_controller._draft_timer_seq == stale_seq + 1
            await drain_to_app(stale_seq + 2)
            assert calls == []
            assert editor._inline_diff is None
            assert app.diff_controller._draft_timer is not None

            # Triggering background workspace autosave while the diff debounce timer is
            # pending must not synchronously recompute or cut the diff debounce short.
            app._flush_workspace(background=True)
            await pilot.pause(0)
            await pilot.pause(0)
            assert calls == []
            assert editor._inline_diff is None
            assert app.diff_controller._draft_timer is not None

            # Once typing pauses past the debounce delay, the diff updates cleanly once.
            async with asyncio.timeout(3):
                while not calls or editor._inline_diff is None:
                    await pilot.pause(0.05)
                    await app.workers.wait_for_complete()
            await pilot.pause(0)
            assert len(calls) == 1
            assert called_at[0] - last_edit_at >= debounce_delay - 0.05
            assert calls[0].startswith("-- note!select")
            assert editor._inline_diff is not None
            assert app.query_one(UnifiedDiffBar).display

    asyncio.run(scenario())


def test_toolbar_git_diff_toggle_swaps_diffs_on_and_off_and_stays_synced(tmp_path):
    """The toolbar Diff On/Off toggle matches the View toggle and stays synced across actions."""
    repo = _make_dbt_repo(tmp_path / "shop")
    stg = repo / "models" / "staging" / "stg_orders.sql"
    stg.write_text(stg.read_text(encoding="utf-8").replace("legacy_flag", "new_flag"), encoding="utf-8", newline="\n")

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        async with app.run_test(size=(145, 42)) as pilot:
            app.open_dbt_file(str(repo), "models/staging/stg_orders.sql")
            await pilot.pause(0.35)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)

            toggle = app.query_one("#git-diff-controls")
            on_btn = app.query_one("#git-diff-on", Button)
            off_btn = app.query_one("#git-diff-off", Button)
            view_controls = app.query_one("#dbt-view-controls")
            bar = app.query_one(UnifiedDiffBar)

            assert toggle.display and toggle.is_on_screen
            assert toggle.region.y == view_controls.region.y and view_controls.region.right <= toggle.region.x
            assert on_btn.has_class("selected") and not off_btn.has_class("selected")
            assert "Alt+Shift+G" in str(on_btn.tooltip) and "Alt+Shift+G" in str(off_btn.tooltip)
            assert bar.display and "legacy_flag" in "\n".join(_rendered_lines(app.editor))

            # Clicking Off hides inline diffs and the diff bar and returns focus to the editor.
            assert await pilot.click(off_btn)
            await pilot.pause(0.1)
            assert app.editor.has_focus
            assert off_btn.has_class("selected") and not on_btn.has_class("selected")
            assert not bar.display and app.editor._inline_diff is None
            assert "legacy_flag" not in "\n".join(_rendered_lines(app.editor))

            # Typing while diff is Off does not re-enable diffs after the debounce interval.
            app.editor.move_cursor((0, 0))
            await pilot.press("-")
            await pilot.pause(0.5)
            await app.workers.wait_for_complete()
            assert not bar.display and app.editor._inline_diff is None
            assert off_btn.has_class("selected")

            # Clicking On restores diffs including edits made while off.
            assert await pilot.click(on_btn)
            await pilot.pause(0.15)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert app.editor.has_focus
            assert on_btn.has_class("selected") and not off_btn.has_class("selected")
            assert bar.display and app.editor._inline_diff is not None
            rendered = "\n".join(_rendered_lines(app.editor))
            assert "legacy_flag" in rendered and "-select" in rendered

            # Shortcut Alt+Shift+G stays in sync with the toolbar toggle.
            await pilot.press("alt+shift+g")
            await pilot.pause(0.1)
            assert off_btn.has_class("selected") and not on_btn.has_class("selected") and not bar.display
            await pilot.press("alt+shift+g")
            await pilot.pause(0.15)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert on_btn.has_class("selected") and not off_btn.has_class("selected") and bar.display

            # Keyboard left/right navigation works between segments just like View.
            on_btn.focus()
            await pilot.press("right")
            assert off_btn.has_focus
            await pilot.press("left")
            assert on_btn.has_focus

            # Unlinked scratch page hides the toggle; returning to the dbt file restores it.
            linked_page = app._document_identity
            app.action_new_query()
            await pilot.pause(0.1)
            assert not toggle.display
            app.open_page(linked_page)
            await pilot.pause(0.15)
            await app.workers.wait_for_complete()
            assert toggle.display and on_btn.has_class("selected")

    asyncio.run(scenario())


def test_adding_newlines_in_git_diff_keeps_cursor_inside_editor_viewport(tmp_path):
    """Adding new lines at the bottom or inside a git diff must never scroll the cursor past the bottom."""
    repo = _make_dbt_repo(tmp_path / "shop")
    model = repo / "models" / "staging" / "stg_orders.sql"
    lines = [f"  col_{i}," for i in range(1, 22)]
    model.write_text("select\n" + "\n".join(lines) + "\nfrom {{ source('raw', 'orders') }}\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "multiline model")

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        async with app.run_test(size=(120, 30)) as pilot:
            app.open_dbt_file(str(repo), "models/staging/stg_orders.sql")
            await pilot.pause(0.35)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)

            ed = app.editor
            ed.focus()
            assert not app.query_one(UnifiedDiffBar).display

            def assert_cursor_visible(context: str) -> tuple[int, int, int]:
                cy = ed.wrapped_document.location_to_offset(ed.cursor_location).y
                sy = ed.scroll_offset.y
                sh = ed.scrollable_content_region.height
                assert sy <= cy < sy + sh, (
                    f"{context}: cursor visual row {cy} outside visible [{sy}, {sy + sh}) "
                    f"(cursor={ed.cursor_location}, max_scroll_y={ed.max_scroll_y})"
                )
                return cy, sy, sh

            # 1) Add new lines repeatedly at the bottom of the file, including the very first edit
            #    that causes UnifiedDiffBar to appear and shrink the editor viewport.
            ed.move_cursor((ed.document.line_count - 1, len(ed.document[-1])))
            await pilot.pause(0.1)
            assert_cursor_visible("before first enter")
            for step in range(4):
                await pilot.press("enter")
                assert_cursor_visible(f"immediately after enter #{step + 1}")
                await pilot.pause(0.42)
                await app.workers.wait_for_complete()
                await pilot.pause(0.1)
                assert_cursor_visible(f"after debounced diff #{step + 1}")
            assert app.query_one(UnifiedDiffBar).display

            # 2) Split an existing line at the bottom visible row (creating a removed ghost line above cursor).
            sh = ed.scrollable_content_region.height
            ed.scroll_to(y=0, animate=False, immediate=True, force=True)
            bottom_row = sh - 1
            ed.move_cursor((bottom_row, 4))
            await pilot.pause(0.1)
            assert_cursor_visible("before splitting bottom visible row")
            await pilot.press("enter")
            assert_cursor_visible("immediately after splitting bottom visible row")
            await pilot.pause(0.42)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert_cursor_visible("after debounced diff on split bottom row")

            # 3) Toggling Diff Off then back On with cursor at bottom row keeps cursor visible when bar reappears.
            ed.move_cursor((ed.document.line_count - 1, len(ed.document[-1])))
            await pilot.pause(0.05)
            assert await pilot.click("#git-diff-off")
            await pilot.pause(0.1)
            ed.move_cursor((ed.document.line_count - 1, len(ed.document[-1])))
            await pilot.press("enter")
            assert_cursor_visible("after enter with diff off")
            assert await pilot.click("#git-diff-on")
            await pilot.pause(0.2)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert_cursor_visible("after toggling diff back on at bottom row")

    asyncio.run(scenario())


def test_editing_below_multiline_diff_ghosts_does_not_jump_viewport(tmp_path):
    """Pressing Enter below a block of removed diff ghosts keeps the screen anchored cleanly."""
    repo = _make_dbt_repo(tmp_path / "shop")
    model = repo / "models" / "staging" / "stg_orders.sql"
    orig = [f"select {i} as col_{i}," for i in range(1, 26)]
    model.write_text("\n".join(orig) + "\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "25 lines")
    modified = [f"select {i * 10} as new_col_{i}," if i <= 10 else f"select {i} as col_{i}," for i in range(1, 26)]
    model.write_text("\n".join(modified) + "\n", encoding="utf-8", newline="\n")

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        async with app.run_test(size=(120, 30)) as pilot:
            app.open_dbt_file(str(repo), "models/staging/stg_orders.sql")
            await pilot.pause(0.4)
            await app.workers.wait_for_complete()
            await pilot.pause(0.15)

            ed = app.editor
            ed.focus()
            ed.scroll_to(y=12, animate=False, immediate=True, force=True)
            ed.move_cursor((8, 5))
            await pilot.pause(0.1)
            before_screen_row = ed.wrapped_document.location_to_offset(ed.cursor_location).y - ed.scroll_offset.y

            await pilot.press("enter")
            immed_screen_row = ed.wrapped_document.location_to_offset(ed.cursor_location).y - ed.scroll_offset.y
            assert immed_screen_row == before_screen_row + 1

            await pilot.pause(0.45)
            await app.workers.wait_for_complete()
            await pilot.pause(0.15)
            after_cy = ed.wrapped_document.location_to_offset(ed.cursor_location).y
            after_sy = ed.scroll_offset.y
            after_screen_row = after_cy - after_sy
            assert after_screen_row == before_screen_row + 1
            assert after_sy <= after_cy < after_sy + ed.scrollable_content_region.height

    asyncio.run(scenario())


@pytest.mark.parametrize("completion", ["enabled", "muted", "disabled"])
def test_backslash_commands_with_git_diff_leave_no_command_in_draft_or_file(tmp_path, completion):
    repo = _make_dbt_repo(tmp_path / "shop")
    model = repo / "models/staging/stg_orders.sql"
    draft = model.read_text(encoding="utf-8").replace("legacy_flag", "new_flag")
    model.write_text(draft, encoding="utf-8", newline="\n")

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        app.session.update_settings(intellisense=completion != "disabled")
        async with app.run_test(size=(130, 35)) as pilot:
            app.open_dbt_file(str(repo), "models/staging/stg_orders.sql")
            editor = app.editor

            async def diff_ready():
                async with asyncio.timeout(5):
                    while editor._inline_diff is None:
                        await pilot.pause(0.05)
                await pilot.pause()

            await diff_ready()
            assert app.query_one("#git-diff-on", Button).has_class("selected")
            assert "legacy_flag" in "\n".join(_rendered_lines(editor))
            editor.focus()
            if completion == "muted":
                await pilot.press("escape")

            for command in ("ai", "settings"):
                editor.focus()
                # No separating space: remove only the command, not the following FROM.
                editor.move_cursor((4, 0))
                await pilot.press("backslash", *command)
                await diff_ready()
                assert app.palette.suggestions_visible
                assert app.palette.view.entries[app.palette.highlighted].action == command
                app._flush_workspace(background=True)
                await app.workers.wait_for_complete()
                assert model.read_text(encoding="utf-8") == draft

                await pilot.press(app.session.completion_keys["completion_accept"])
                await pilot.pause()
                assert editor.text == draft
                assert editor.cursor_location == (4, 0)
                if command == "ai":
                    assert app.ai_panel.display and app.ai_panel.has_focus_within
                    assert all(chat.status != "working" for chat in app.ai_chats.chats.values())
                    app.ai_panel.action_close()
                else:
                    assert isinstance(app.screen, SettingsScreen)
                    await pilot.press("escape")

                await diff_ready()
                app._flush_workspace(background=True)
                await app.workers.wait_for_complete()
                assert editor.text == model.read_text(encoding="utf-8") == draft
                assert "\\" + command not in "\n".join(_rendered_lines(editor))
                assert app.query_one(UnifiedDiffBar).display
                assert not app.session.history

    asyncio.run(scenario())





def test_queued_revert_never_follows_a_different_pending_file(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    first, second = "models/staging/stg_orders.sql", "models/marts/dim_rollup.sql"

    async def scenario():
        app = _app_for_project(tmp_path, repo, auto_accept=False)
        async with app.run_test(size=(150, 50)) as pilot:
            await pilot.pause()
            controller = app.diff_controller
            before = controller.begin_omp_turn(str(repo))
            for path in (first, second):
                (repo / path).write_bytes(b"select 88 as order_id\n")
            controller.finish_omp_turn(
                str(repo), before, turn_id="t1", chat_id="c1", chat_title="AI",
                turn_number=1, prompt="edit two", auto_apply=False,
            )
            app.open_dbt_file(str(repo), first)
            await pilot.pause()
            button = app.query_one("#diff-revert-hunk", Button)
            assert button.is_on_screen
            button.press()
            app.open_dbt_file(str(repo), second)
            await pilot.pause()
            assert app._dbt_file["path"] == second
            assert controller.active_manager().locked_ai_paths() == {first, second}
            assert all((repo / path).read_bytes() == b"select 88 as order_id\n" for path in (first, second))

            # Keep must not silently resolve a newer version than the one shown.
            (repo / second).write_bytes(b"select 99 as order_id\n")
            app.query_one("#diff-accept-hunk", Button).press()
            await pilot.pause()
            assert second in controller.active_manager().locked_ai_paths()
            assert app.query_one("#diff-external-warning").is_on_screen
            assert (repo / second).read_bytes() == b"select 99 as order_id\n"

    asyncio.run(scenario())


def test_keep_and_stage_and_click_away_streamlined_flow(tmp_path):
    """Click-away OMP turns finish cleanly: Pending review offers Keep & Stage; Auto-Apply lands in GIT_DIFF with Stage."""
    repo = _make_dbt_repo(tmp_path / "shop")
    orders = "models/staging/stg_orders.sql"
    rollup = "models/marts/dim_rollup.sql"
    updated_orders = (repo / orders).read_text(encoding="utf-8") + "-- pending while away\n"
    updated_rollup = (repo / rollup).read_text(encoding="utf-8") + "-- auto-applied 1-step\n"

    async def scenario():
        started = asyncio.Event()
        proceed = asyncio.Event()

        async def delayed_turn(transport, frame):
            pid = str(frame.get("id") or "")
            started.set()
            await proceed.wait()
            (repo / orders).write_text(updated_orders, encoding="utf-8")
            await transport.emit_native_tool("edit", {"path": orders})
            await transport.emit_text("Updated orders.")
            await transport.finish_turn(pid, status="completed", settled=True)

        app = _app_for_project(tmp_path, repo, auto_accept=False)
        install_omp(app.session, delayed_turn)
        async with app.run_test(size=(155, 52)) as pilot:
            app.open_dbt_file(str(repo), orders)
            app.action_ai()
            await pilot.pause()
            app.ai_panel.query_one("#ai-input", TextArea).load_text("Annotate orders")
            app.ai_panel.action_send()
            await asyncio.wait_for(started.wait(), 3)
            # User clicks away to a different file and hides the AI panel while OMP is running!
            app.open_dbt_file(str(repo), rollup)
            app.ai_panel.action_close()
            await pilot.pause()
            proceed.set()
            await finish_chat(app, pilot)
            await pilot.pause(0.15)
            # Pending review recorded orders while user was away!
            assert (repo / orders).read_text(encoding="utf-8") == updated_orders
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW and orders in mgr.locked_ai_paths()

            # Open edited file -> one-click Keep & Stage resolves review AND stages in Git!
            app.open_dbt_file(str(repo), orders)
            await pilot.pause(0.15)
            assert app.query_one("#diff-accept-stage", Button).is_on_screen
            assert await pilot.click("#diff-accept-stage")
            await pilot.pause(0.2)
            assert mgr.mode == DiffMode.GIT_DIFF and not mgr.locked_ai_paths()
            assert not app.editor.diff_lock_reason
            staged = _git(repo, "diff", "--cached", "--name-only").splitlines()
            assert orders in staged

            # Auto-Apply ON writes directly into unlocked GIT_DIFF (recorded in turn history)
            # and offers 1-click Stage file right in UnifiedDiffBar!
            app.session.update_settings(ai_auto_accept=True)
            install_omp(app.session, script_steps(disk_writes={rollup: updated_rollup}, reply="Updated rollup."))
            app.ai_chats.providers_changed()
            app.open_dbt_file(str(repo), rollup)
            await send_chat(app, pilot, "Annotate rollup")
            await pilot.pause(0.2)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)
            assert (repo / rollup).read_text(encoding="utf-8") == updated_rollup
            assert mgr.mode == DiffMode.GIT_DIFF and not mgr.locked_ai_paths()
            assert not app.editor.diff_lock_reason
            assert app.query_one("#diff-stage-file", Button).is_on_screen
            assert await pilot.click("#diff-stage-file")
            await pilot.pause(0.2)
            await app.workers.wait_for_complete()
            staged = _git(repo, "diff", "--cached", "--name-only").splitlines()
            assert rollup in staged

    asyncio.run(scenario())
