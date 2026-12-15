"""Real project review across shared AI Edits (ShadowGit turn history) and Git sidebar views."""
from __future__ import annotations

from textual.widgets import Button, Input, OptionList, Static, Tab, Tabs, TextArea

from datapug.diff_state import DiffMode
from datapug.tui.diff_view import BranchCompareScreen, DbtBuildSelectorScreen, UnifiedDiffBar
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
async def test_ai_edits_sidebar_tracks_shadow_git_turns_jumps_to_chat_keeps_and_reverts(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    orders = "models/staging/stg_orders.sql"
    schema = "models/staging/schema.yml"
    original_orders = (repo / orders).read_text(encoding="utf-8")
    original_schema = (repo / schema).read_text(encoding="utf-8")
    updated_orders = original_orders + "-- AI review\n"
    updated_schema = original_schema.replace("Unchanged sibling model", "Older orders")
    turn = script_steps(
        disk_writes={orders: updated_orders, schema: updated_schema},
        reply="Updated orders and schema.",
    )
    app = project_app(tmp_path, repo, turn, auto_accept=False)
    async with app.run_test(size=(165, 60)) as pilot:
        app.open_dbt_file(str(repo), orders)
        await send_chat(app, pilot, "Annotate orders and document the legacy sibling")
        owner = app.ai_panel.chat
        assert owner is not None and owner.last_turn_id
        assert (repo / orders).read_text(encoding="utf-8") == updated_orders
        assert (repo / schema).read_text(encoding="utf-8") == updated_schema

        ai_tab = app.query_one("#sidebar-ai-edits", Tab)
        assert str(ai_tab.label) == "AI Edits (2)"
        assert await pilot.click(ai_tab)
        await _settle(app, pilot)
        listing = app.query_one("#ai-edit-files", OptionList)
        assert listing.is_on_screen and listing.option_count == 2
        assert all("Pending · " in str(opt.prompt) for opt in listing.options)

        # Open Chat button jumps straight back to the owning chat conversation
        assert await pilot.click("#review-open-chat")
        await _settle(app, pilot)
        assert app.ai_panel.is_on_screen and app.ai_panel.chat is owner

        # Return to AI Edits, inspect Diff modal, open file with unlocked UnifiedDiffBar, then Keep All
        assert await pilot.click(ai_tab)
        await _settle(app, pilot)
        assert await pilot.click("#review-turn-diff")
        await _settle(app, pilot)
        assert "+-- AI review" in app.screen.query_one("#dbt-diff-text", TextArea).text
        await pilot.press("escape")

        await _open_item(app, pilot, "stg_orders.sql")
        assert app._dbt_file and app._dbt_file["path"] == orders
        assert app.query_one(UnifiedDiffBar).display
        assert not app.editor.diff_lock_reason  # Unlocked!

        assert await pilot.click("#review-accept-all")
        await _settle(app, pilot)
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.GIT_DIFF
        assert all("Applied · " in str(opt.prompt) for opt in listing.options)

        # Revert Turn restores both files back to the pre-turn ShadowGit baseline!
        assert await pilot.click("#review-revert-turn")
        await _settle(app, pilot)
        assert (repo / orders).read_text(encoding="utf-8") == original_orders
        assert (repo / schema).read_text(encoding="utf-8") == original_schema
        assert all("Reverted · " in str(opt.prompt) for opt in listing.options)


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
async def test_non_git_workspace_still_tracks_ai_edits_and_never_reports_git_clean(tmp_path):
    home = tmp_path / "shop"
    (home / "models").mkdir(parents=True)
    (home / "dbt_project.yml").write_text("name: shop\nversion: '1.0'\n", encoding="utf-8")
    (home / "models/base.sql").write_text("select 1 as id\n", encoding="utf-8")
    path = "models/new_model.sql"
    turn = script_steps(disk_writes={path: "select 42 as id\n"})
    app = project_app(tmp_path, home, turn, auto_accept=False)
    async with app.run_test(size=(148, 52)) as pilot:
        app.open_dbt_file(str(home), "models/base.sql")
        await send_chat(app, pilot, "Create a new model")
        assert (home / path).read_text(encoding="utf-8") == "select 42 as id\n"
        assert await pilot.click("#sidebar-git")
        assert app.query_one("#git-sidebar-init").is_on_screen
        assert "clean" not in str(app.query_one("#git-sidebar-hint", Static).content).lower()
        assert await pilot.click("#sidebar-ai-edits")
        await _settle(app, pilot)
        assert await pilot.click("#review-revert-turn")
        await _settle(app, pilot)
        assert not (home / path).exists() and not app.session.history
