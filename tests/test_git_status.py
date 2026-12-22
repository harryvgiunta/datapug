"""Local Git integration tests; fixtures never depend on a user's repository or remotes."""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from datapug import git as dbt_git
from datapug_dbt.dbt import DbtError
from datapug.git import GitChange, create_git_branch, git_change_diff, git_status


def put(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


def snapshot(home):
    result = git_status(home)
    assert result is not None
    return result


def test_nested_status_rename_and_both_diff_layers(repo):
    root, git = repo
    home = root / "nested"
    put(home, "dbt_project.yml", "name: sample\ntarget-path: custom\n")
    put(home, "model.sql", "select 'head'\n")
    put(home, "old [1].md", "unchanged contents\n")
    for path in ("outside.sql", "nested/profiles.yml", "nested/custom/compiled.sql"):
        put(root, path, "private-before\n")
    git("add", ".")
    git("commit", "-qm", "initial")
    assert snapshot(home).changes == ()
    git("mv", "--", "nested/old [1].md", "nested/new \u03bb.md")
    put(home, "model.sql", "select 'index'\n")
    git("add", "--", "nested/model.sql")
    put(home, "model.sql", "select 'disk'\n")
    for path in ("outside.sql", "nested/profiles.yml", "nested/custom/compiled.sql"):
        put(root, path, "private-after\n")
    put(home, "notes/new.sql", "keep-untracked-private\n")
    status = snapshot(home)
    assert status.root == root and status.branch == "trunk"
    rows = {row.path: row for row in status.changes}
    renamed = rows["nested/new \u03bb.md"]
    assert (renamed.xy, renamed.original) == ("R ", "nested/old [1].md")
    staged = dbt_git.git_staged_diff(home, status)
    assert "similarity index 100%\nrename from nested/old [1].md\nrename to nested/new \u03bb.md\n" in staged
    assert "--- a/nested/model.sql\n+++ b/nested/model.sql\n@@ -1 +1 @@\n-select 'head'\n+select 'index'\n" in staged
    assert "select 'disk'" not in staged and "private" not in staged
    assert rows["nested/model.sql"].xy == "MM"
    assert rows["nested/notes/new.sql"].xy == "??"
    patch = git_change_diff(home, status, rows["nested/model.sql"])
    assert "Staged" in patch and "-select 'head'\n+select 'index'" in patch
    assert "Working tree" in patch and "-select 'index'\n+select 'disk'" in patch
    for path in ("outside.sql", "nested/profiles.yml", "nested/custom/compiled.sql", "nested/notes/new.sql"):
        preview = git_change_diff(home, status, rows[path])
        assert "private" not in preview


@pytest.mark.parametrize("already_staged", [False, True])
def test_diff_refuses_an_index_changed_since_status(repo, already_staged):
    root, git = repo
    put(root, "model.sql", "base\n")
    git("add", ".")
    git("commit", "-qm", "base")
    if already_staged:
        put(root, "model.sql", "first staged version\n")
        git("add", "model.sql")
    put(root, "model.sql", "second version\n")
    before = snapshot(root)
    git("add", "model.sql")
    if already_staged:
        put(root, "model.sql", "unstaged tail\n")  # Same MM flags, different index blob.
    with pytest.raises(DbtError, match="Refresh"):
        git_change_diff(root, before, before.changes[0])
    after = snapshot(root)
    assert "+second version" in git_change_diff(root, after, after.changes[0])


def test_staged_patch_matches_git_for_added_empty_and_deleted_files(repo):
    root, git = repo
    old = put(root, "removed.sql", "select 1\n")
    git("add", ".")
    git("commit", "-qm", "base")
    old.unlink()
    put(root, "new.sql", "select 2")
    put(root, "empty.sql", "")
    git("add", "-A")
    status = snapshot(root)
    expected = git("diff", "--cached", "--no-color", "--abbrev=7", "--src-prefix=a/", "--dst-prefix=b/")
    assert dbt_git.git_staged_diff(root, status) == expected.decode()
    assert "+++ /dev/null\n" in dbt_git.git_staged_diff(root, status, "removed.sql")


def test_branch_preserves_index_worktree_and_rejects_stale_targets(repo, tmp_path, monkeypatch):
    root, git = repo
    put(root, "tracked.sql", "head\n")
    git("add", ".")
    git("commit", "-qm", "base")
    git("branch", "existing")
    put(root, "tracked.sql", "index\n")
    git("add", "tracked.sql")
    put(root, "tracked.sql", "disk\n")
    put(root, "untracked.sql", "untracked\n")
    hooks = tmp_path / "custom-hooks"
    hook = put(hooks, "post-checkout", "#!/bin/sh\nprintf invoked > ran-hook\n")
    hook.chmod(0o755)
    git("config", "core.hooksPath", str(hooks))
    monitor = put(hooks, "monitor", "#!/bin/sh\nprintf invoked > ran-monitor\n")
    monitor.chmod(0o755)
    git("config", "core.fsmonitor", str(monitor))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "unrelated"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "wrong-index"))
    before = snapshot(root)
    for name in ("-orphan", "@{-1}", "x..y", "existing", "trunk", "", "a\nb"):
        with pytest.raises(DbtError):
            create_git_branch(root, before, name)
    other = root / "another-project"
    other.mkdir()
    with pytest.raises(DbtError, match="project changed"):
        create_git_branch(other, before, "wrong-target")
    create_git_branch(root, before, "topic/one")
    after = snapshot(root)
    assert (after.branch, after.head, after.changes) == ("topic/one", before.head, before.changes)
    assert git("show", ":tracked.sql") == b"index\n"
    assert (root / "tracked.sql").read_bytes() == b"disk\n"
    assert (root / "untracked.sql").read_bytes() == b"untracked\n"
    assert not (root / "ran-hook").exists() and not (root / "ran-monitor").exists()
    with pytest.raises(DbtError, match="HEAD changed"):
        create_git_branch(root, before, "stale-branch")
    git("-c", "core.fsmonitor=false", "commit", "-qm", "advance HEAD")
    with pytest.raises(DbtError, match="HEAD changed"):
        create_git_branch(root, after, "stale-commit")
    assert git("branch", "--list", "stale-*", "wrong-target") == b""


def test_replaced_repository_with_same_head_is_not_a_valid_target(repo, tmp_path):
    root, git = repo
    git("commit", "--allow-empty", "-qm", "initial")
    before = snapshot(root)
    moved = root.rename(tmp_path / "previous")
    shutil.copytree(moved, root)
    with pytest.raises(DbtError, match="project changed"):
        create_git_branch(root, before, "wrong-repository")
    assert git("branch", "--list", "wrong-repository") == b""


def test_unborn_detached_and_linked_worktree(repo, tmp_path):
    root, git = repo
    put(root, "model.sql", "select 1\n")
    git("add", ".")
    unborn = snapshot(root)
    assert unborn.branch == "trunk" and [(r.xy, r.path) for r in unborn.changes] == [("A ", "model.sql")]
    assert "+select 1" in git_change_diff(root, unborn, unborn.changes[0])
    create_git_branch(root, unborn, "first")
    assert snapshot(root).branch == "first" and git("show", ":model.sql") == b"select 1\n"
    git("commit", "-qm", "base")
    linked = tmp_path / "linked worktree"
    git("worktree", "add", "--detach", str(linked))
    detached = snapshot(linked)
    assert detached.root == linked and detached.head[:7] in detached.branch and "detached" in detached.branch
    create_git_branch(linked, detached, "linked-topic")
    assert snapshot(linked).branch == "linked-topic" and snapshot(root).branch == "first"


def test_no_repository_missing_git_and_broken_status(repo, tmp_path, monkeypatch):
    root, _ = repo
    outside = tmp_path / "outside"
    outside.mkdir()
    assert git_status("") is None and git_status(outside) is None
    (root / ".git" / "index").write_bytes(b"not an index: credential-must-not-appear\n")
    with pytest.raises(DbtError) as err:
        git_status(root)
    assert "credential" not in str(err.value)
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert git_status(root) is None


def test_oversized_status_and_preview_never_return_partial_results(repo, monkeypatch):
    root, git = repo
    put(root, "model.sql", "baseline\n")
    git("add", ".")
    git("commit", "-qm", "base")
    put(root, "model.sql", "updated content\n" * 4000)
    status = snapshot(root)
    with pytest.raises(DbtError, match="preview limit"):
        git_change_diff(root, status, status.changes[0])
    monkeypatch.setattr(dbt_git, "_STATUS_LIMIT", 10)
    with pytest.raises(DbtError, match="display limit"):
        git_status(root)


def test_rename_from_profile_never_previews_either_side(repo):
    root, git = repo
    put(root, "profiles.yml", "password: secret-contents\n")
    git("add", ".")
    git("commit", "-qm", "base")
    git("mv", "profiles.yml", "visible.yml")
    put(root, "visible.yml", "password: other-secret\n")
    status = snapshot(root)
    row, = status.changes
    assert row.original == "profiles.yml" and row.path == "visible.yml"
    assert "Metadata only" in git_change_diff(root, status, row)
    staged = dbt_git.git_staged_diff(root, status)
    assert "Metadata only" in staged and "secret" not in staged


def test_missing_project_file_never_exposes_profiles_or_former_artifacts(repo):
    root, git = repo
    config = put(root, 'dbt_project.yml', 'name: sample\ntarget-path: generated\n')
    profile = put(root, 'profiles.yaml', 'old password\n')
    artifact = put(root, 'generated/private.sql', 'sensitive SQL\n')
    git('add', '.')
    git('commit', '-qm', 'initial')
    artifact.write_bytes(b'new sensitive SQL\n')
    status = snapshot(root)
    config.unlink()  # Disappeared after status was captured, before the preview.
    change = next(row for row in status.changes if row.path == 'generated/private.sql')
    assert 'exclusions' in git_change_diff(root, status, change)
    git('add', '-u')
    git('commit', '-qm', 'remove dbt project')
    profile.write_bytes(b'new password\n')
    status = snapshot(root)
    assert 'Metadata only' in git_change_diff(root, status, status.changes[0])


def test_saved_diff_accepts_joined_emoji_but_refuses_binary_and_cr_line_flood(repo):
    root, git = repo
    path = put(root, 'model.sql', 'select 1\n')
    git('add', '.')
    git('commit', '-qm', 'initial')
    for contents in ('select \'\U0001f469\u200d\U0001f4bb\'', 'private\0bytes', 'a\r' * 2001):
        path.write_bytes(contents.encode())
        status = snapshot(root)
        if contents.endswith('\r'):
            with pytest.raises(DbtError, match='line limit'):
                git_change_diff(root, status, status.changes[0])
        else:
            preview = git_change_diff(root, status, status.changes[0])
            assert 'Metadata only' in preview if '\0' in contents else contents in preview


def test_new_symlink_cannot_redirect_an_open_preview(repo, tmp_path):
    root, git = repo
    put(root, "model.sql", "baseline\n")
    git("add", ".")
    git("commit", "-qm", "base")
    path = put(root, "model.sql", "dirty\n")
    status = snapshot(root)
    path.unlink()
    try:
        path.symlink_to(put(tmp_path, "outside.sql", "sensitive\n"))
    except OSError:
        pytest.skip("symlink creation is not permitted")
    assert "Metadata only" in git_change_diff(root, status, status.changes[0])


def test_unmerged_record_is_reported_without_a_two_way_patch(repo):
    root, git = repo
    put(root, "model.sql", "base\n")
    git("add", ".")
    git("commit", "-qm", "initial")
    git("switch", "-qc", "other")
    put(root, "model.sql", "theirs\n")
    git("commit", "-qam", "other side")
    git("switch", "-q", "trunk")
    put(root, "model.sql", "ours\n")
    git("commit", "-qam", "our side")
    with pytest.raises(subprocess.CalledProcessError):
        git("merge", "--no-edit", "other")
    status = snapshot(root)
    assert status.changes == (GitChange("UU", "model.sql"),)
    assert "Unmerged" in git_change_diff(root, status, status.changes[0])


def test_repo_filter_cannot_run_during_status(repo):
    root, git = repo
    put(root, "model.sql", "baseline\n")
    git("add", ".")
    git("commit", "-qm", "base")
    put(root, ".gitattributes", "*.sql filter=custom\n")
    git("config", "filter.custom.clean", "echo invoked > ran-filter; cat")
    path = put(root, "model.sql", "modified\n")  # Same size; Git must compare the contents.
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 2))
    try:
        status = snapshot(root)
    except DbtError:
        pass  # Git may refuse to inspect a file that needs its disabled filter.
    else:
        assert any((r.xy, r.path) == (" M", "model.sql") for r in status.changes)
    assert not (root / "ran-filter").exists()


def test_dirty_submodule_counts_in_full_status_without_previewing_its_contents(repo):
    root, git = repo
    child = root / "dependency"
    child.mkdir()
    git("init", "-q", "-b", "nested", cwd=child)
    put(child, "model.sql", "committed\n")
    git("add", ".", cwd=child)
    git("commit", "-qm", "child base", cwd=child)
    put(root, ".gitmodules", '[submodule "dependency"]\n\tpath = dependency\n\turl = ./dependency\n')
    git("add", ".")
    git("commit", "-qm", "record gitlink")
    assert snapshot(root).changes == ()
    put(child, "model.sql", "private submodule text\n")
    status = snapshot(root)
    row, = status.changes
    assert row.path == "dependency" and row.xy == " M" and row.submodule
    assert "Metadata only" in git_change_diff(root, status, row)
    git("config", "submodule.dependency.ignore", "all")
    assert snapshot(root).changes == ()


@pytest.mark.skipif(os.name == "nt", reason="Windows filenames cannot contain control characters")
def test_control_and_non_utf8_path_records_are_not_split_or_lost(repo):
    root, _ = repo
    names = ("two\nlines.sql", 'tab\tand"quote.sql', os.fsdecode(b"bad-\xff.sql"))
    for name in names:
        put(root, name, "select 1\n")
    assert {row.path for row in snapshot(root).changes} == set(names)
