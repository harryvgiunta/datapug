"""Exercise the Git tab against local worktrees, including split index/working edits."""
from __future__ import annotations

import subprocess

import pytest
from textual import events
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, Tab, TextArea

from datapug.dbt import DbtError
from datapug.dbt_git import (
    git_commit,
    git_stage_all,
    git_stage_path,
    git_unstage_all,
    git_unstage_path,
)
from datapug.tui.diff_view import InitGitScreen
from datapug.tui.git_status import GitStatusScreen
from tests.omp_test_support import project_app
from tests.test_change_review import _settle
from tests.test_dbt_exchange import project, put
from tests.test_git_status import snapshot
from tests.test_native_tui import async_test
from tests.test_phase1_runner_and_git_sync import _init_repo_with_remote, _run_git


async def open_git(app, pilot):
    await _settle(app, pilot)
    await pilot.press("alt+3")
    assert await pilot.click("#sidebar-git")
    await _settle(app, pilot)


async def click(app, pilot, action):
    assert await pilot.click(f"#git-sidebar-{action}")
    await _settle(app, pilot)


async def row_action(app, pilot, listing, caption):
    assert await pilot.hover(listing, offset=(1, 0))
    await pilot.pause()
    line = listing.render_line(0).text
    assert caption in line
    assert await pilot.click(listing, offset=(line.index(caption) + 1, 0))
    await _settle(app, pilot)


def test_bulk_index_changes_only_touch_reviewed_safe_project_paths(repo):
    root, git = repo
    home = project(root, extra={"target-path": "generated"})
    removed = put(home, "models/drop.sql", "select 1\n")
    put(home, "models/edit.sql", "select 0\n")
    put(root, "other.sql", "select 0\n")
    git("add", ".")
    git("commit", "-qm", "base")
    removed.unlink()
    put(home, "models/edit.sql", "select 1\n")
    put(home, "models/new [1].sql", "select 2\n")
    put(root, "other.sql", "select 3\n")
    git("add", "other.sql")
    put(root, "outside.txt", "outside\n")
    for path in (".env", ".env.local", "profiles.yml", "secret.json", "key.pem", "generated/compiled.sql",
                 "models/draft.sql", "logs/dbt.log"):
        put(home, path, "private\n")
    assert git_stage_all(home, snapshot(home), drafts=("models/draft.sql",)).ok
    assert set(git("diff", "--cached", "--name-only").decode().splitlines()) == {
        "other.sql", "project/models/new [1].sql", "project/models/drop.sql", "project/models/edit.sql",
    }
    assert git_unstage_all(home, snapshot(home), project_only=True).ok
    assert git("diff", "--cached", "--name-only").strip() == b"other.sql"
    assert not removed.exists() and (home / "models/edit.sql").read_text() == "select 1\n"


def test_stale_stage_and_commit_cannot_adopt_other_index_changes(repo):
    root, git = repo
    home = project(root)
    put(home, "models/edit.sql", "select 1\n")
    git("add", ".")
    git("commit", "-qm", "initial")
    original = git("rev-parse", "HEAD")
    put(home, "models/edit.sql", "select 2\n")
    before = snapshot(home)
    put(home, "models/surprise.sql", "select 3\n")
    with pytest.raises(DbtError, match="file list changed"):
        git_stage_all(home, before)
    assert not git("diff", "--cached", "--name-only")
    assert git_stage_path(home, snapshot(home), "project/models/edit.sql").ok
    reviewed = snapshot(home)
    put(home, "models/edit.sql", "select 4\n")
    git("add", "project/models/edit.sql")
    with pytest.raises(DbtError, match="Staged files changed"):
        git_commit(home, reviewed, "do not commit replacement")
    with pytest.raises(DbtError, match="selected file changed"):
        git_unstage_path(home, reviewed, "project/models/edit.sql")
    assert git("rev-parse", "HEAD") == original
    assert git("show", ":project/models/edit.sql").strip() == b"select 4"
    git("switch", "-qc", "other")
    with pytest.raises(DbtError, match="branch changed"):
        git_stage_path(home, reviewed, "project/models/surprise.sql")


def test_unborn_unstage_and_rename_restore_both_index_paths(repo):
    root, git = repo
    home = project(root)
    put(home, "models/original.sql", "select 7\n")
    assert git_stage_all(home, snapshot(home)).ok
    assert git_unstage_all(home, snapshot(home), project_only=True).ok
    assert not git("ls-files") and (home / "models/original.sql").is_file()
    git("add", ".")
    git("commit", "-qm", "initial")
    git("mv", "project/models/original.sql", "project/models/current.sql")
    assert git_unstage_path(home, snapshot(home), "project/models/current.sql").ok
    assert not git("diff", "--cached", "--name-only")
    assert (home / "models/current.sql").read_text() == "select 7\n"


@async_test
async def test_click_stage_and_unstage_commit_index_only_then_push_and_pull(tmp_path):
    bare, work, home = _init_repo_with_remote(tmp_path)
    original = _run_git(bare, "rev-parse", "main")
    path = "models/orders.sql"
    put(home, path, "select 10 as id\n")
    app = project_app(tmp_path, home)
    async with app.run_test(size=(144, 40)) as pilot:
        await open_git(app, pilot)
        working = app.query_one("#review-files", OptionList)
        ready = app.query_one("#git-ready", OptionList)
        commit = app.query_one("#git-sidebar-commit", Button)
        message = app.query_one("#git-sidebar-message", Input)
        assert commit.disabled and not ready.is_on_screen
        assert not message.is_on_screen and not commit.is_on_screen
        assert "Stage" not in working.render_line(0).text
        assert not app.query_one("#git-sidebar-push").is_on_screen
        await row_action(app, pilot, working, "Stage")
        assert _run_git(work, "show", ":project/models/orders.sql") == b"select 10 as id\n"
        assert ready.is_on_screen and not working.is_on_screen and commit.disabled
        message.value = "orders "
        await pilot.pause()
        await row_action(app, pilot, ready, "Unstage")
        assert not message.is_on_screen and message.value == "orders "
        assert not _run_git(work, "diff", "--cached", "--name-only")
        assert (home / path).read_text() == "select 10 as id\n"
        working.focus()
        await pilot.pause()
        assert "Stage" in working.render_line(0).text
        assert path in str(app.query_one("#git-sidebar-path", Static).content)
        await pilot.press("space")
        await _settle(app, pilot)
        assert ready.is_on_screen and not working.is_on_screen
        assert message.is_on_screen and message.value == "orders "
        put(home, path, "select 20 as id\n")
        await click(app, pilot, "refresh")
        assert "orders.sql" in str(ready.options[0].prompt) and "orders.sql" in str(working.options[0].prompt)
        assert "Earlier version" in str(ready.options[0].prompt)
        assert "Newer edits not staged" in str(working.options[0].prompt)
        assert working.region.y < ready.region.y < message.region.y < commit.region.y
        assert app.query_one("#sidebar-git", Tab).label_text == "Git (1)"
        await click(app, pilot, "staged-diff")
        patch = app.screen.query_one("#dbt-diff-text", TextArea).text
        assert "+select 10" in patch and "select 20" not in patch
        assert "GIT · STAGED · HEAD → index" in str(app.screen.query_one("#staged-scope", Static).content)
        assert await pilot.click("#staged-back")
        assert ready.has_focus and "orders.sql" in str(ready.highlighted_option.prompt)
        await pilot.press("enter")
        await _settle(app, pilot)
        assert await pilot.click("#staged-continue")
        assert message.has_focus
        await pilot.press("end", *"update")
        assert not commit.disabled and "1 file locally" in str(commit.label)
        assert await pilot.click("#sidebar-runs")
        assert await pilot.click("#sidebar-git")
        assert message.value == "orders update"
        await click(app, pilot, "commit")
        assert _run_git(work, "log", "-1", "--format=%s").strip() == b"orders update"
        assert _run_git(work, "show", "HEAD:project/models/orders.sql") == b"select 10 as id\n"
        assert (home / path).read_text() == "select 20 as id\n" and _run_git(bare, "rev-parse", "main") == original
        assert not message.value and not ready.is_on_screen and working.is_on_screen
        assert "Committed locally · not pushed" in str(app.query_one("#git-sidebar-result", Static).content)
        assert not commit.is_on_screen and not message.is_on_screen
        assert "(1)" in str(app.query_one("#git-sidebar-push", Button).label)
        await click(app, pilot, "push")
        assert not app.query_one("#git-sidebar-push").is_on_screen
        assert _run_git(bare, "rev-parse", "main") == _run_git(work, "rev-parse", "HEAD")
        other = tmp_path / "other"
        _run_git(tmp_path, "clone", str(bare), str(other))
        put(other / "project", "models/incoming.sql", "select 3\n")
        _run_git(other, "add", "project/models/incoming.sql")
        _run_git(other, "commit", "-qm", "remote model")
        _run_git(other, "push", "origin", "main")
        await click(app, pilot, "pull")
        assert (home / "models/incoming.sql").read_text() == "select 3\n"
        assert (home / path).read_text() == "select 20 as id\n"
        await click(app, pilot, "more")
        assert isinstance(app.screen, GitStatusScreen)
        await pilot.press("escape")


@async_test
async def test_review_staged_distinguishes_file_headers_from_changed_sql_comments(tmp_path):
    _, work, home = _init_repo_with_remote(tmp_path)
    path = "models/orders.sql"
    put(home, path, "-- a/old [note]\nselect 1\n")
    _run_git(work, "commit", "-qam", "comment")
    put(home, path, "-- b/new [note]\nselect 1\n")
    _run_git(work, "add", "project/" + path)
    app = project_app(tmp_path, home)
    async with app.run_test(size=(100, 32)) as pilot:
        await open_git(app, pilot)
        await click(app, pilot, "staged-diff")
        area = app.screen.query_one("#dbt-diff-text", TextArea)
        assert area.read_only and not area.soft_wrap
        lines = area.text.splitlines()

        def style(prefix):
            row = next(i for i, line in enumerate(lines) if line.startswith(prefix))
            return next(s.style for s in area.render_line(row) if s.text.strip())

        assert style("diff --git ").bold and style("@@ ").bold
        assert style("--- a/project/").bold and style("+++ b/project/").bold
        removed = style("--- a/old [note]").color.get_truecolor()
        added = style("+-- b/new [note]").color.get_truecolor()
        assert removed.red > removed.green and added.green > added.red
        assert style(" select 1").color not in (style("--- a/old").color, style("+-- b/new").color)
        await pilot.press("ctrl+a")
        assert area.selected_text == area.text and "\x1b" not in area.selected_text


@async_test
async def test_compact_staged_review_targets_exact_version_and_returns_to_origin(tmp_path):
    _, work, home = _init_repo_with_remote(tmp_path)
    first, second = "models/a.sql", "models/b.sql"
    put(home, first, "select 1\n")
    put(home, second, "select 2\n")
    _run_git(work, "add", "project/" + first, "project/" + second)
    put(home, second, "select 3\n")
    app = project_app(tmp_path, home)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_git(app, pilot)
        ready = app.query_one("#git-ready", OptionList)
        ready.focus()
        await pilot.press("down", "enter")
        await _settle(app, pilot)
        patch = app.screen.query_one("#dbt-diff-text", TextArea).text
        assert "+select 2" in patch and "select 1" not in patch and "select 3" not in patch
        for selector in ("#staged-continue", "#staged-unstage", "#staged-back"):
            button = app.screen.query_one(selector, Button)
            assert app.screen.region.contains_region(button.region)
            assert button.content_region.width >= len(str(button.label))
        await pilot.press("escape")
        assert ready.has_focus and "b.sql" in str(ready.highlighted_option.prompt)
        await click(app, pilot, "staged-diff")
        assert app.screen.query_one("#staged-unstage", Button).disabled
        app.screen.query_one("#staged-file", Select).value = "project/" + first
        await pilot.pause()
        assert await pilot.click("#staged-unstage")
        await _settle(app, pilot)
        assert _run_git(work, "diff", "--cached", "--name-only").strip() == b"project/models/b.sql"
        assert (home / first).read_text() == "select 1\n"
        ready.focus()
        await pilot.press("enter")
        await _settle(app, pilot)
        _run_git(work, "add", "project/" + second)
        assert await pilot.click("#staged-unstage")
        await _settle(app, pilot)
        assert _run_git(work, "show", ":project/" + second) == b"select 3\n"
        assert "changed" in str(app.query_one("#git-sidebar-result", Static).content).lower()


@async_test
async def test_compact_add_all_skips_private_files_and_publish_is_separate(tmp_path):
    bare, work, home = _init_repo_with_remote(tmp_path)
    _run_git(work, "switch", "-c", "reports")
    put(work, "outside.sql", "select 9\n")
    put(home, "profiles.yml", "password: local\n")
    put(home, "models/new.sql", "select 4\n")
    app = project_app(tmp_path, home)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_git(app, pilot)
        working = app.query_one("#review-files", OptionList)
        assert any("New" in str(o.prompt) and "new.sql" in str(o.prompt) for o in working.options)
        assert any("Protected" in str(o.prompt) and "profiles.yml" in str(o.prompt) for o in working.options)
        await click(app, pilot, "add-all")
        assert _run_git(work, "diff", "--cached", "--name-only").strip() == b"project/models/new.sql"
        await click(app, pilot, "unstage-all")
        assert not _run_git(work, "diff", "--cached", "--name-only")
        await click(app, pilot, "add-all")
        field = app.query_one("#git-sidebar-message", Input)
        field.value = "new report"
        field.focus()
        await pilot.press("enter")
        await _settle(app, pilot)
        assert _run_git(work, "log", "-1", "--format=%s").strip() == b"new report"
        assert not _run_git(bare, "branch", "--list", "reports")
        assert "Publish" in str(app.query_one("#git-sidebar-push", Button).label)
        await click(app, pilot, "push")
        assert _run_git(bare, "rev-parse", "reports") == _run_git(work, "rev-parse", "HEAD")
        assert _run_git(work, "rev-parse", "--abbrev-ref", "@{u}").strip() == b"origin/reports"


@async_test
async def test_init_with_existing_ignore_never_stages_private_configuration(tmp_path):
    home = project(tmp_path)
    put(home, ".gitignore", "custom.log\n")
    put(home, "models/example.sql", "select 1\n")
    put(home, ".env.production", "not for version control\n")
    put(home, "profiles.yml", "private: true\n")
    app = project_app(tmp_path, home)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_git(app, pilot)
        assert not (home / ".git").exists()
        await click(app, pilot, "init")
        assert isinstance(app.screen, InitGitScreen) and not (home / ".git").exists()
        assert app.screen.query_one("#init-git-commit", Checkbox).value
        assert await pilot.click("#init-git-confirm")
        await _settle(app, pilot)
        # The modal's dismissal callback schedules the first native status read.
        await app.git_badge.workers.wait_for_complete()
        await pilot.pause()
        assert set(_run_git(home, "ls-files").splitlines()) == {b".gitignore", b"dbt_project.yml", b"models/example.sql"}
        assert not app.query_one("#git-sidebar-init").is_on_screen
        assert app.query_one("#git-sidebar-push", Button).disabled


@async_test
async def test_conflicts_and_foreign_staged_paths_block_quick_commit(tmp_path):
    _, work, home = _init_repo_with_remote(tmp_path)
    path = "models/orders.sql"
    _run_git(work, "switch", "-c", "other")
    put(home, path, "select 3\n")
    _run_git(work, "commit", "-qam", "theirs")
    _run_git(work, "switch", "main")
    put(home, path, "select 2\n")
    _run_git(work, "commit", "-qam", "ours")
    with pytest.raises(subprocess.CalledProcessError):
        _run_git(work, "merge", "--no-edit", "other")
    app = project_app(tmp_path, home)
    async with app.run_test(size=(120, 36)) as pilot:
        await open_git(app, pilot)
        app.query_one("#git-sidebar-message", Input).value = "blocked"
        await pilot.pause()
        hint = app.query_one("#git-sidebar-hint", Static)
        assert "conflict" in str(hint.content).lower()
        assert app.query_one("#git-sidebar-add-all", Button).disabled
        assert app.query_one("#git-sidebar-commit", Button).disabled
        _run_git(work, "merge", "--abort")
        put(work, "outside.md", "outside\n")
        _run_git(work, "add", "outside.md")
        await click(app, pilot, "refresh")
        assert "outside" in str(hint.content).lower()
        assert "outside.md" in str(app.query_one("#git-ready", OptionList).options[0].prompt)
        assert app.query_one("#git-sidebar-commit", Button).disabled


@async_test
async def test_failed_hook_keeps_message_and_reloads_clean_editor(tmp_path):
    _, work, home = _init_repo_with_remote(tmp_path)
    path = "models/orders.sql"
    put(home, path, "select 2 as id\n")
    _run_git(work, "add", "project/models/orders.sql")
    hook = put(work, ".git/hooks/pre-commit", "#!/bin/sh\nprintf 'select 77 as id\\n' > project/models/orders.sql\nexit 1\n")
    hook.chmod(0o755)
    before = _run_git(work, "rev-parse", "HEAD")
    app = project_app(tmp_path, home)
    async with app.run_test(size=(140, 40)) as pilot:
        app.open_dbt_file(str(home), path)
        await open_git(app, pilot)
        field = app.query_one("#git-sidebar-message", Input)
        field.value = "try again"
        await pilot.pause()
        await click(app, pilot, "commit")
        assert _run_git(work, "rev-parse", "HEAD") == before
        assert "select 77" in app.editor.text and field.value == "try again"
        assert "failed" in str(app.query_one("#git-sidebar-result", Static).content).lower()


@async_test
async def test_unique_suffixes_distinguish_staged_and_unstaged_paths(tmp_path):
    _, work, home = _init_repo_with_remote(tmp_path)
    put(home, "models/east/daily/orders.sql", "select 1\n")
    put(home, "models/west/daily/orders.sql", "select 2\n")
    put(home, "models/east/summary.sql", "select 3\n")
    _run_git(work, "add", "project/models/east/daily/orders.sql")
    app = project_app(tmp_path, home)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_git(app, pilot)
        working = app.query_one("#review-files", OptionList)
        staged = app.query_one("#git-ready", OptionList)
        assert "east/daily/orders.sql" in str(staged.options[0].prompt)
        assert "models/" not in str(staged.options[0].prompt)
        labels = [str(option.prompt) for option in working.options]
        assert any("west/daily/orders.sql" in label for label in labels)
        assert any("summary.sql" in label and "east/" not in label for label in labels)
        staged.focus()
        await pilot.pause()
        assert "Unstage" in staged.render_line(0).text
        assert "models/east/daily/orders.sql" in str(app.query_one("#git-sidebar-path", Static).content)
        await pilot.press("space")
        await _settle(app, pilot)
        assert not _run_git(work, "diff", "--cached", "--name-only")


@async_test
async def test_row_action_requires_same_left_press_and_release_across_refresh(tmp_path):
    _, work, home = _init_repo_with_remote(tmp_path)
    put(home, "models/b.sql", "select 1\n")
    put(home, "models/c.sql", "select 2\n")
    app = project_app(tmp_path, home)
    async with app.run_test(size=(120, 36)) as pilot:
        await open_git(app, pilot)
        listing = app.query_one("#review-files", OptionList)
        listing.focus()
        await pilot.pause()
        x = listing.render_line(0).text.index("Stage")

        async def release(row):
            # Pilot.mouse_up doesn't synthesize a Click like the terminal driver does.
            assert await pilot.hover(listing, offset=(x, row))
            style = next(segment.style for segment in listing.render_line(row)
                         if segment.style and "stage_file" in segment.style.meta)
            listing.post_message(events.Click(listing, x, row, 0, 0, 1, False, False, False, style=style))
            await _settle(app, pilot)
            assert not _run_git(work, "diff", "--cached", "--name-only")

        assert await pilot.mouse_down(listing, offset=(x, 0))
        await release(1)
        assert await pilot.mouse_down(listing, offset=(x, 0), button=3)
        await release(0)
        assert await pilot.mouse_down(listing, offset=(x, 0))
        put(home, "models/a.sql", "select 3\n")
        app.git_badge.request_status()
        await _settle(app, pilot)
        assert "a.sql" in str(listing.options[0].prompt)
        await release(0)


@async_test
async def test_unsaved_row_cannot_stage_or_replace_earlier_index(tmp_path):
    _, work, home = _init_repo_with_remote(tmp_path)
    path = "models/orders.sql"
    put(home, path, "select 2\n")
    _run_git(work, "add", "project/" + path)
    put(home, path, "select 3\n")
    app = project_app(tmp_path, home)
    async with app.run_test(size=(80, 24)) as pilot:
        app.open_dbt_file(str(home), path)
        await _settle(app, pilot)
        app._dbt_file["revision"] = "0" * 64
        await open_git(app, pilot)
        listing = app.query_one("#review-files", OptionList)
        assert "Unsaved" in str(listing.options[0].prompt)
        assert app.query_one("#git-sidebar-add-all", Button).disabled
        listing.focus()
        await pilot.press("space")
        await _settle(app, pilot)
        assert _run_git(work, "show", ":project/" + path) == b"select 2\n"
