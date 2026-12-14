"""Real project review across shared sidebar views, independent of the editor overlay."""
from __future__ import annotations

from textual.widgets import Button, Input, OptionList, Static, Tab, Tabs, TextArea

from datapug.diff_state import DiffMode
from datapug.tui.diff_view import BranchCompareScreen, DbtBuildSelectorScreen, UnifiedDiffBar
from datapug.tui.pending_edits import FileReviewBar, NewFileReview
from tests.omp_test_support import project_app, script_steps, send_chat
from tests.test_lineage_diff_and_selector import _git, _make_dbt_repo
from tests.test_native_tui import async_test


async def _settle(app, pilot):
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def _open_item(app, pilot, path):
    listing = next(panel for panel in app.query("#review-files, #ai-edit-files") if panel.is_on_screen)
    listing.highlighted = next(i for i, option in enumerate(listing.options) if path in str(option.prompt))
    listing.focus()
    await pilot.press("enter")
    await _settle(app, pilot)


@async_test
async def test_compare_keeps_actions_visible_when_resized_or_scrolled(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    app = project_app(tmp_path, repo)
    async with app.run_test(size=(132, 43)) as pilot:
        await _settle(app, pilot)
        app.diff_controller.open_branch_compare()
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, BranchCompareScreen)
        card = screen.query_one("#compare-card")
        for width, height in ((132, 43), (80, 24), (48, 17), (106, 30)):
            await pilot.resize_terminal(width, height)
            await pilot.pause()
            assert screen.region.contains_region(card.region)
            for action in ("clear", "local", "set-baseline", "submit", "cancel"):
                button = screen.query_one(f"#compare-{action}", Button)
                assert card.region.contains_region(button.region), (card.region, action, button.region)
                assert button.content_region.width >= len(str(button.label)), (action, button.region)
            if height == 17:
                screen.query_one("#compare-target", Input).value = ""
                assert await pilot.click("#compare-submit")
                await pilot.wait_for_scheduled_animations()
                error = screen.query_one("#compare-error", Static)
                assert app.screen is screen and error.content and card.region.contains_region(error.region)
                assert screen.query_one("#compare-target").has_focus
                screen.query_one("#compare-three-dot").focus()
                await pilot.pause()
                await pilot.wait_for_scheduled_animations()
                assert await pilot.click("#compare-three-dot")
        assert await pilot.click("#compare-cancel")
        assert app.screen is not screen


@async_test
async def test_git_list_survives_tab_switches_and_reviews_all_layers_without_inline_diff(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    app = project_app(tmp_path, repo)
    edited = "models/marts/dim_rollup.sql"
    removed = "models/staging/stg_legacy.sql"
    added = "models/staging/new_orders.sql"
    async with app.run_test(size=(158, 54)) as pilot:
        app.action_runs()
        await _settle(app, pilot)
        assert app.query_one("#sidebar-git", Tab).label_text == "Git (0)"
        (repo / edited).write_text("select 20 as order_id\n", encoding="utf-8")
        _git(repo, "add", edited)
        (repo / edited).write_text("select 30 as order_id\n", encoding="utf-8")
        (repo / added).write_text("select 40 as id\n", encoding="utf-8")
        (repo / removed).unlink()
        (repo / "notes.txt").write_text("not a dbt resource", encoding="utf-8")
        before = _git(repo, "status", "--porcelain")
        app.diff_controller.toggle_git_diff()
        assert await pilot.click("#sidebar-git")
        await _settle(app, pilot)
        assert app.query_one("#sidebar-git", Tab).label_text == "Git (4)"
        listing = app.query_one("#review-files", OptionList)
        assert listing.is_on_screen and listing.option_count == 4
        assert any("notes.txt" in str(option.prompt) for option in listing.options)
        assert not app.ai_panel.is_on_screen and not app.runs_panel.is_on_screen
        assert listing.region.height > 8
        assert await pilot.click("#sidebar-conversations")
        assert app.ai_panel.is_on_screen and not listing.is_on_screen
        assert await pilot.click("#sidebar-git")
        assert listing.is_on_screen
        assert await pilot.click("#review-selector")
        assert isinstance(app.screen, DbtBuildSelectorScreen)
        plan = app.screen.plan
        assert {"dim_rollup", "new_orders", "fct_legacy_report"} <= set(plan.selectors)
        assert "stg_legacy" not in plan.selectors and "notes" not in plan.selectors
        await pilot.press("escape")
        await _open_item(app, pilot, removed.rsplit('/', 1)[-1])
        assert "old_id" in app.screen.query_one("#dbt-diff-text", TextArea).text
        assert not (repo / removed).exists()
        await pilot.press("escape")
        await _open_item(app, pilot, edited.rsplit('/', 1)[-1])
        assert app._dbt_file and app._dbt_file["path"] == edited and "select 30" in app.editor.text
        assert app.diff_controller.git_diff_enabled
        assert await pilot.click("#review-diff")
        await _settle(app, pilot)
        diff = app.screen.query_one("#dbt-diff-text", TextArea).text
        assert "+select 20" not in diff and "-select 20" in diff and "+select 30" in diff
        assert 'GIT · STAGED' not in diff
        assert diff.index('-select 20') > diff.index('GIT · UNSTAGED · index → working tree')
        await pilot.press("escape")
        assert _git(repo, "status", "--porcelain") == before
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "finish review")
        app.git_badge.request_status()
        await _settle(app, pilot)
        assert app.query_one("#sidebar-git", Tab).label_text == "Git (0)"
        assert not listing.display and "clean" in str(app.query_one("#git-sidebar-hint", Static).content).lower()


@async_test
async def test_pending_and_published_ai_changes_are_independent_of_git_and_chat_selection(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    human = "models/marts/dim_rollup.sql"
    orders = "models/staging/stg_orders.sql"
    schema = "models/staging/schema.yml"
    (repo / human).write_text("select 99 as order_id\n", encoding="utf-8")
    original = (repo / orders).read_text(encoding="utf-8")
    updated = original + "-- AI review\n"
    turn = script_steps([
        ("write_file", {"path": orders, "content": updated}),
        ("edit_file", {"path": schema, "old_text": "Unchanged sibling model", "new_text": "Older orders"}),
    ])
    app = project_app(tmp_path, repo, turn, auto_accept=False)
    async with app.run_test(size=(165, 60)) as pilot:
        app.open_dbt_file(str(repo), orders)
        await send_chat(app, pilot, "Annotate orders and document the legacy sibling")
        owner = app.ai_panel.chat
        assert owner is not None and set(owner.file_patches()) == {orders, schema}
        ai = app.query_one("#sidebar-ai-edits", Tab)
        assert str(ai.label) == "AI Edits (2)"
        app.ai_panel.action_clear()
        app.action_runs()
        await pilot.pause()
        assert await pilot.click(ai)
        assert await pilot.click("#review-selector")
        assert isinstance(app.screen, DbtBuildSelectorScreen)
        assert set(app.screen.plan.selectors) == {"stg_orders", "stg_legacy"}
        assert app.screen.query_one("#selector-run", Button).disabled
        await pilot.press("escape")
        assert (repo / orders).read_text(encoding="utf-8") == original
        await _open_item(app, pilot, orders)
        assert app.ai_panel.chat is owner and app.editor.pending_patch is owner.file_patches()[orders]
        assert app.query_one("#sidebar-tabs", Tabs).active_tab is ai
        assert app.query_one("#ai-edit-files").is_on_screen and not app.ai_panel.is_on_screen
        assert "PROPOSED · NOT WRITTEN" in str(app.query_one("#proposal-scope", Static).content)
        assert "of 2" in str(app.query_one("#proposal-scope", Static).content)
        assert not app.query_one(UnifiedDiffBar).display
        assert not app.query_one("#apply-file").is_on_screen
        assert app.query_one("#proposal-apply").has_focus
        await pilot.press("tab")
        assert app.query_one("#proposal-skip").has_focus
        await pilot.press("tab")
        assert app.query_one("#proposal-next").has_focus
        assert await pilot.click("#proposal-group")
        assert not app.query_one("#proposal-apply").is_on_screen
        assert "2 files" in str(app.query_one("#proposal-bundle", Button).label)
        assert await pilot.click("#proposal-bundle")
        await _settle(app, pilot)
        assert app.ai_panel.chat is owner and app.ai_panel.is_on_screen
        assert app.query_one("#ai-review-files").has_focus
        assert (repo / orders).read_text() == original and "Unchanged sibling" in (repo / schema).read_text()
        assert await pilot.click(ai)
        await _open_item(app, pilot, orders)
        assert await pilot.click("#proposal-skip")
        assert not app.editor.pending_patch and (repo / orders).read_text() == original
        assert set(owner.file_patches()) == {orders, schema}
        await _open_item(app, pilot, orders)
        assert await pilot.click("#proposal-group")
        assert await pilot.click("#apply-file")
        await _settle(app, pilot)
        manager = app.diff_controller.active_manager()
        assert manager and manager.is_locked(orders) and str(ai.label) == "AI Edits (2)"
        assert not app.query_one(FileReviewBar).display and app.query_one(UnifiedDiffBar).display
        assert "1 file" in str(app.query_one("#diff-bulk", Button).label)
        assert await pilot.click("#sidebar-git")
        await _settle(app, pilot)
        assert await pilot.click("#review-selector")
        assert isinstance(app.screen, DbtBuildSelectorScreen)
        assert set(app.screen.plan.selectors) == {"stg_orders", "dim_rollup"}
        await pilot.press("escape")
        assert manager.mode == DiffMode.AI_REVIEW and manager.is_locked(orders)
        assert await pilot.click(ai)
        await _open_item(app, pilot, schema)
        assert app.editor.pending_patch is owner.file_patches()[schema]
        await _open_item(app, pilot, orders)
        assert app.editor.diff_lock_reason and (repo / orders).read_text(encoding="utf-8") == updated
        assert await pilot.click("#diff-accept-hunk")
        await _settle(app, pilot)
        assert not manager.is_locked(orders) and str(ai.label) == "AI Edits (1)"
        assert not _git(repo, "diff", "--cached", "--name-only")
        assert await pilot.click("#review-selector")
        assert isinstance(app.screen, DbtBuildSelectorScreen)
        assert set(app.screen.plan.selectors) == {"stg_legacy"}
        await pilot.press("escape")
        app.ai_chats.close_tab(owner.id)
        await pilot.pause()
        assert str(ai.label) == "AI Edits (0)"
        assert app.query_one("#sidebar-git", Tab).label_text == "Git (2)"
        assert "Unchanged sibling" in (repo / schema).read_text() and not app.session.history


@async_test
async def test_review_tabs_share_one_strip_and_reopen_without_starting_a_chat(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    path = "models/staging/stg_orders.sql"
    (repo / path).write_text("select 123 as order_id\n", encoding="utf-8")
    app = project_app(tmp_path, repo)
    async with app.run_test(size=(144, 40)) as pilot:
        await _settle(app, pilot)
        await pilot.press("alt+3")
        tabs = app.query_one("#sidebar-tabs", Tabs)
        peers = [tabs.query_one(f"#sidebar-{name}", Tab) for name in ("conversations", "runs", "ai-edits", "git")]
        assert [tab.label_text for tab in peers] == ["Conversations", "Runs", "AI Edits (0)", "Git (1)"]
        assert all(tab.region.y == tabs.region.y and tabs.region.contains_region(tab.region) for tab in peers)
        assert all(left.region.right <= right.region.x for left, right in zip(peers, peers[1:]))
        assert not app.query_one("#change-review").is_on_screen
        await pilot.press("right")
        assert tabs.active_tab is peers[2] and app.query_one("#review-empty").is_on_screen
        assert not app.runs_panel.is_on_screen and not app.ai_panel.is_on_screen
        await pilot.press("right")
        assert tabs.active_tab is peers[3] and app.query_one("#review-files").is_on_screen
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert not app.editor.is_on_screen and app.query_one("#review-files").is_on_screen
        assert await pilot.click("#assistant-close")
        assert app.editor.is_on_screen and app.editor.has_focus
        assert await pilot.click("#show-sidebar")
        assert tabs.active_tab is peers[3] and app.query_one("#review-files").is_on_screen
        await _open_item(app, pilot, "stg_orders.sql")
        assert app.editor.is_on_screen and app.editor.has_focus and "123" in app.editor.text
        assert await pilot.click("#show-sidebar")
        assert await pilot.click(peers[2])
        assert app.set_dbt_enabled(False)
        await pilot.pause()
        assert app.runs_panel.is_on_screen and tabs.active_tab is peers[1]
        assert not peers[2].is_on_screen and not peers[3].is_on_screen
        assert not app.ai_chats.chats and not app.session.pane_visibility["ai"]


@async_test
async def test_new_file_link_is_review_only_and_non_git_is_not_reported_clean(tmp_path):
    home = tmp_path / "shop"
    (home / "models").mkdir(parents=True)
    (home / "dbt_project.yml").write_text("name: shop\nversion: '1.0'\n", encoding="utf-8")
    (home / "models/base.sql").write_text("select 1 as id\n", encoding="utf-8")
    path = "models/new_model.sql"
    turn = script_steps([("write_file", {"path": path, "content": "select 42 as id\n"})])
    app = project_app(tmp_path, home, turn, auto_accept=False)
    async with app.run_test(size=(148, 52)) as pilot:
        app.open_dbt_file(str(home), "models/base.sql")
        await send_chat(app, pilot, "Create a new model")
        assert await pilot.click("#sidebar-git")
        assert app.query_one("#git-sidebar-init").is_on_screen
        assert "clean" not in str(app.query_one("#git-sidebar-hint", Static).content).lower()
        assert await pilot.click("#sidebar-ai-edits")
        await _open_item(app, pilot, path)
        assert isinstance(app.screen, NewFileReview)
        await pilot.press("escape")
        assert not (home / path).exists() and not app.session.history


@async_test
async def test_partial_apply_switches_comparison_and_stale_companion_cannot_run_hooks(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    orders = "models/staging/stg_orders.sql"
    schema = "models/staging/schema.yml"
    original = (repo / orders).read_text(encoding="utf-8")
    partial = "-- reviewed first\n" + original
    final = partial + "-- still pending\n"
    turn = script_steps([
        ("write_file", {"path": orders, "content": final}),
        ("edit_file", {"path": schema, "old_text": "Unchanged sibling model", "new_text": "Older orders"}),
    ])
    app = project_app(tmp_path, repo, turn, auto_accept=False)
    app.session.update_settings(ai_post_hooks=("compile", "test"), ai_dbt_hooks_authorized=True)
    async with app.run_test(size=(165, 60)) as pilot:
        app.open_dbt_file(str(repo), orders)
        await send_chat(app, pilot, "Annotate orders and document the legacy sibling")
        chat = app.ai_panel.chat
        assert chat and app.editor.pending_patch and len(app.editor.pending_patch.hunks) == 2
        assert "compile → test" in str(app.query_one("#proposal-warning", Static).content)
        assert await pilot.click("#proposal-next")
        assert app.editor.has_focus and "edit 2/2" in str(app.query_one("#proposal-scope", Static).content)
        assert (repo / orders).read_text() == original
        await pilot.press("alt+j")
        assert "edit 1/2" in str(app.query_one("#proposal-scope", Static).content)
        assert await pilot.click("#proposal-apply")
        await _settle(app, pilot)
        assert (repo / orders).read_text() == partial
        assert app.editor.diff_lock_reason and app.editor.pending_patch is chat.file_patches()[orders]
        assert app.query_one(FileReviewBar).display and not app.query_one(UnifiedDiffBar).display
        app.editor.focus()
        await pilot.press("escape")
        assert not app.query_one(FileReviewBar).display and app.query_one(UnifiedDiffBar).display
        assert app.editor.diff_lock_reason and (repo / orders).read_text() == partial
        app.pending_edits.open(chat, orders)
        await pilot.pause()
        assert not app.query_one(UnifiedDiffBar).display
        assert await pilot.click("#proposal-group")
        assert await pilot.click("#apply-file")
        await _settle(app, pilot)
        assert (repo / orders).read_text() == final and set(chat.file_patches()) == {schema}
        app.pending_edits.open(chat, schema)
        await pilot.pause()
        external = (repo / schema).read_bytes() + b"\n# teammate edit\n"
        (repo / schema).write_bytes(external)
        assert await pilot.click("#proposal-group")
        assert await pilot.click("#apply-file")
        await _settle(app, pilot)
        assert (repo / schema).read_bytes() == external and (repo / orders).read_text() == final
        assert chat.validation_error and not app.query_one(FileReviewBar).display
        assert not app.session.history and not app.runs.records
