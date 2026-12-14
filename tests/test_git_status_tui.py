"""The Git footer and branch form use the active project, not the process cwd."""
from __future__ import annotations

import asyncio

import pytest
from textual.widgets import Button, Input, OptionList, Static, TextArea

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select, workspace
from tests.toolbar_support import action_available, choose_action


@pytest.fixture
def git_project(repo):
    directory, git = repo
    root = project(directory)
    put(root, "models/current.sql", "select 1\n")
    git("add", "--", "project")
    git("commit", "-qm", "baseline")
    return root, git


def test_git_overview_and_branch_preserve_every_layer(tmp_path, parquet_source, git_project):
    root, git = git_project
    head = git("rev-parse", "HEAD")

    async def scenario():
        session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace")
        app = DataPugApp(session)
        async with app.run_test(size=(110, 36)) as pilot:
            badge = app.query_one("#git-status", Button)
            assert not badge.display
            tree = await open_home(app, pilot, root)
            assert badge.display and "clean" in str(badge.label) and "trunk" in str(badge.label)

            model = put(root, "models/current.sql", "select 2\n")
            git("add", "--", "project/models/current.sql")
            put(root.parent, "outside project.txt", "not staged\n")
            await select(tree, pilot, ("file", "models/current.sql"))
            page = app._document_identity
            app.editor.load_text("select 3\n")
            async with asyncio.timeout(5):
                while model.read_text() != "select 3\n":
                    await pilot.pause()
            await app.workers.wait_for_complete()
            assert model.read_text() == "select 3\n" and "dirty" in str(badge.label)
            before = git("status", "--porcelain=v1", "-z")

            await pilot.press("alt+g")
            await app.workers.wait_for_complete()
            files = app.screen.query_one("#git-changes", OptionList)
            labels = [str(files.get_option_at_index(i).prompt) for i in range(files.option_count)]
            assert any("Untracked" in label and "outside project.txt" in label for label in labels)
            staged = app.screen.query_one("#git-staged", OptionList)
            assert "Earlier version" in str(staged.options[0].prompt)
            files.highlighted = next(i for i, label in enumerate(labels) if "current.sql" in label)
            assert "Newer edits not staged" in labels[files.highlighted]
            files.focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            patch = app.screen.query_one("#dbt-diff-text", TextArea).text
            assert "GIT · UNSTAGED · index → working tree" in patch
            assert "-select 1" not in patch and "+select 2" not in patch
            assert "-select 2" in patch and "+select 3" in patch
            await pilot.press("escape")
            staged.focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            patch = app.screen.query_one("#dbt-diff-text", TextArea).text
            assert "-select 1" in patch and "+select 2" in patch and "select 3" not in patch
            assert "HEAD → index" in str(app.screen.query_one("#staged-scope", Static).content)
            assert await pilot.click("#staged-back")
            assert staged.has_focus and "current.sql" in str(staged.highlighted_option.prompt)
            assert await pilot.click("#git-staged-diff")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert await pilot.click("#staged-continue")
            assert app.screen.query_one("#git-commit-message").has_focus

            name = app.screen.query_one("#git-branch-name", Input)
            name.value = "trunk"
            name.focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert name.value == "trunk"
            assert str(app.screen.query_one("#dbt-message", Static).content) == "A branch with that name already exists."
            assert git("branch", "--show-current").strip() == b"trunk"
            name.value = "review/changes"
            assert await pilot.click("#git-create-branch")
            await app.workers.wait_for_complete()
            assert git("branch", "--show-current").strip() == b"review/changes"
            assert git("rev-parse", "HEAD") == head and git("status", "--porcelain=v1", "-z") == before
            assert "review/changes" in str(badge.label) and "dirty" in str(badge.label)
            await pilot.press("escape")
            assert app._document_identity == page and app.editor.text == model.read_text() == "select 3\n"

    asyncio.run(scenario())


def test_inline_toggle_displays_head_changes_only_on_linked_page(tmp_path, git_project):
    root, git = git_project
    put(root, "models/current.sql", "select 2\n")

    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path / "workspace", dbt_root=root))
        async with app.run_test(size=(160, 55)) as pilot:
            app.open_dbt_file(str(root), "models/current.sql")
            await pilot.pause(0.2)
            await app.workers.wait_for_complete()
            async def inline_label():
                assert await pilot.click("#query-actions")
                menu = app.screen.query_one("#query-action-list", OptionList)
                assert menu.has_focus
                label = str(menu.get_option("dbt-inline-toggle").prompt)
                await pilot.press("escape")
                return label

            # Inline Git diff is active automatically on modified linked Git files.
            on_label = await inline_label()
            assert "on" in on_label.lower()
            assert "select 1" in app.editor.render_line(0).text
            assert "select 2" in app.editor.render_line(1).text and app.editor.text == "select 2\n"

            # Toggling via Actions menu hides inline diff, and toggling again restores it.
            await choose_action(app, pilot, "dbt-inline-toggle")
            await app.workers.wait_for_complete()
            off_label = await inline_label()
            assert off_label != on_label
            assert "select 1" not in app.editor.render_line(0).text
            await choose_action(app, pilot, "dbt-inline-toggle")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "select 1" in app.editor.render_line(0).text

            page = app._document_identity
            app.action_new_query()
            assert not await action_available(app, pilot, "dbt-inline-toggle")
            assert "select 1" not in app.editor.render_line(0).text
            app.open_page(page)
            await app.workers.wait_for_complete()
            assert "select 1" in app.editor.render_line(0).text
            # A Git refresh after an external commit must retire the old HEAD
            # projection even when neither the page nor its draft has changed.
            git('add', '--', 'project/models/current.sql')
            git('commit', '-qm', 'adopt current draft')
            app.git_badge.request_status()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert app.editor.render_line(0).text.strip().endswith('select 2')
            assert 'select 1' not in app.editor.render_line(0).text
            # A clean file still offers the toggle before the next edit, even in a narrow editor.
            await pilot.resize_terminal(48, 24)
            await pilot.pause()
            view = app.query_one("#dbt-view-controls")
            toggle = app.query_one("#git-diff-controls")
            assert toggle.is_on_screen and toggle.region.y == view.region.y and view.region.right <= toggle.region.x
            assert toggle.query_one(Static).render_line(0).text.strip() == "Git diffs"
            await pilot.press("alt+shift+g")
            assert app.query_one("#git-diff-off", Button).has_class("selected")
            assert "select 2" in app.editor.render_line(0).text and app.editor.text == "select 2\n"
            assert await inline_label() == off_label
            assert await pilot.click("#git-diff-on")
            assert app.query_one("#git-diff-on", Button).has_class("selected") and app.editor.has_focus

    asyncio.run(scenario())


def test_git_status_retargets_and_revokes_old_branch_form(tmp_path, git_project):
    root, git = git_project
    plain_project = project(tmp_path)

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(80, 24)) as pilot:
            assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(root))
            await app.workers.wait_for_complete()
            badge = app.query_one("#git-status", Button)
            # The worker reveals the badge; the next layout gives it a click target.
            await badge.wait_for_refresh()
            assert await pilot.click(badge)
            await app.workers.wait_for_complete()
            form = app.screen
            put(root, "models/new.sql", "select 4\n")
            await pilot.press("f5")
            await app.workers.wait_for_complete()
            changes = form.query_one("#git-changes", OptionList)
            assert "dirty" in str(badge.label)
            assert "New" in str(changes.options[0].prompt) and "new.sql" in str(changes.options[0].prompt)
            assert not form.query_one("#git-commit-message").is_on_screen
            changes.focus()
            await pilot.pause()
            assert "project/models/new.sql" in str(form.query_one("#git-path", Static).content)
            await pilot.press("space")
            await app.workers.wait_for_complete()
            await pilot.pause()
            message = form.query_one("#git-commit-message", Input)
            assert message.is_on_screen and "locally" in str(form.query_one("#git-commit", Button).label)
            message.value = "partial text"
            staged = form.query_one("#git-staged", OptionList)
            staged.focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert await pilot.click("#staged-unstage")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not message.is_on_screen and message.value == "partial text"
            assert not git("diff", "--cached", "--name-only")
            changes.focus()
            await pilot.press("s")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert message.is_on_screen and message.value == "partial text"
            assert app.set_dbt_project_dir(str(plain_project))
            await app.workers.wait_for_complete()
            assert not badge.display
            assert app.set_dbt_project_dir(str(root))
            await app.workers.wait_for_complete()
            field = form.query_one("#git-branch-name", Input)
            field.value = "stale-form"
            field.focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert not git("branch", "--list", "stale-form")
            assert str(form.query_one("#dbt-message", Static).content) == (
                "The active project changed. Close this dialog and reopen Git status.")
            assert form.query_one("#git-create-branch", Button).disabled
            await pilot.press("escape")
            assert app.set_dbt_enabled(False) and not badge.display

    asyncio.run(scenario())
