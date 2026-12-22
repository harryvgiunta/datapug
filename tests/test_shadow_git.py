"""Comprehensive tests for ShadowGit plumbing ledger and Git state isolation."""
from __future__ import annotations

from hashlib import sha256
import os
from pathlib import Path
import subprocess

import pytest

from datapug.diff_state import DiffMode, DiffStateManager, file_diff_to_inline_changes
from datapug.shadow_git import AI_BASE_REF, ExternalEditConflict, ShadowGit, ShadowGitError, initialize_git_repository


def _run_git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="Test Author",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test Author",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        check=True,
        text=True,
    )
    return proc.stdout


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _run_git(root, "init", "-b", "main")
    _run_git(root, "config", "core.autocrlf", "false")
    return root


def _snapshot_real_git(root: Path) -> tuple[str, str, bytes, int]:
    index_path = root / ".git" / "index"
    index_bytes = index_path.read_bytes() if index_path.exists() else b""
    index_mtime = index_path.stat().st_mtime_ns if index_path.exists() else 0
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=root, env=env, capture_output=True, check=True, text=True
    ).stdout
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, env=env, capture_output=True, check=True, text=True
    ).stdout.strip()
    return status, head, index_bytes, index_mtime


def test_shadow_git_never_touches_real_git_state(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    cache = tmp_path / "cache"
    (repo / "models").mkdir()
    target = repo / "models" / "stg_orders.sql"
    unrelated = repo / "models" / "human.sql"
    target.write_text("select\n  1 as id,\n  2 as amount\n", encoding="utf-8")
    unrelated.write_text("select 10 as x\n", encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "init")

    # Add a failing pre-commit/post-checkout hook to guarantee hooks never execute.
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")

    # Prior uncommitted human edits in both staged and unstaged state.
    unrelated.write_text("select 99 as x\n", encoding="utf-8")
    _run_git(repo, "add", "models/human.sql")
    target.write_text("select\n  1 as id,\n  2 as amount,\n  3 as human_col\n", encoding="utf-8")

    before_state = _snapshot_real_git(repo)

    sg = ShadowGit(repo, cache_dir=cache)
    assert sg.is_real_git
    sg.snapshot_before_ai(["models/stg_orders.sql"], prompt="Add status column")
    assert _snapshot_real_git(repo) == before_state

    # Simulate AI writing to target.
    target.write_text("select\n  1 as id,\n  2 as amount,\n  3 as human_col,\n  'open' as status\n", encoding="utf-8")
    sg.record_after_ai(["models/stg_orders.sql"])
    diffs = sg.diff_ai_review()
    assert len(diffs) == 1 and diffs[0].path == "models/stg_orders.sql"
    # Real git index & HEAD still untouched!
    assert _snapshot_real_git(repo)[1:] == before_state[1:]

    # Revert AI change -> restores exact pre-AI state WITH prior human_col intact!
    sg.revert_file("models/stg_orders.sql")
    assert target.read_text(encoding="utf-8") == "select\n  1 as id,\n  2 as amount,\n  3 as human_col\n"
    assert _snapshot_real_git(repo) == before_state
    assert sg.ai_base_commit() is None


@pytest.mark.parametrize('new_file', [True, False])
def test_accept_yaml_entry_inside_one_hunk_and_revert_the_rest(tmp_path, new_file):
    repo = _init_repo(tmp_path / 'repo')
    _run_git(repo, 'commit', '--allow-empty', '-m', 'initial')
    path = 'sources.yml'
    header = '\ufeffversion: 2\r\nsources:\r\n  - name: raw\r\n    tables:\r\n'
    if not new_file:
        header += '      - name: existing  # human edit\r\n'
        (repo / path).write_bytes(header.encode())
    state = DiffStateManager(repo, cache_dir=tmp_path / 'cache')
    state.begin_ai_turn([path])
    t1, t2 = '      - name: t1\r\n', '      - name: t2\r\n'
    target = (header + t1 + t2).encode()
    (repo / path).write_bytes(target)
    reviewed = state.finish_ai_turn([path])[path]
    assert len(reviewed.hunks) == 1
    real = _snapshot_real_git(repo)
    change = state.accept_file(path, reviewed=reviewed, entry=('source', 'raw', 't2'))
    assert not change.unlocked and path in state.locked_ai_paths() and not state.is_locked(path) and state.mode == DiffMode.AI_REVIEW
    assert (repo / path).read_bytes() == target and _snapshot_real_git(repo) == real
    assert state.shadow.show_ref_file(AI_BASE_REF, path) == header + t2
    with pytest.raises(ShadowGitError):
        state.accept_file(path, reviewed=reviewed, entry=('source', 'raw', 't1'))
    remaining = state.file_diff(path)
    (repo / path).write_bytes(target + b'# external edit\r\n')
    with pytest.raises(ShadowGitError):
        state.accept_file(path, reviewed=remaining, entry=('source', 'raw', 't1'))
    assert state.shadow.show_ref_file(AI_BASE_REF, path) == header + t2
    with pytest.raises(ExternalEditConflict):
        state.revert_all()
    assert (repo / path).read_bytes() == target + b'# external edit\r\n'
    assert path in state.locked_ai_paths() and not state.is_locked(path) and state.shadow.show_ref_file(AI_BASE_REF, path) == header + t2
    (repo / path).write_bytes(target)
    state.revert_all()
    assert (repo / path).read_bytes() == (header + t2).encode()


def test_accept_and_revert_individual_hunks_and_new_deleted_files(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    cache = tmp_path / "cache"
    (repo / "models").mkdir()
    mod = repo / "models" / "orders.sql"
    gone = repo / "models" / "legacy.sql"
    lines = [f"  col_{i}," for i in range(1, 25)]
    base_text = "select\n" + "\n".join(lines) + "\nfrom raw.orders\n"
    mod.write_text(base_text, encoding="utf-8")
    gone.write_text("select * from raw.legacy\n", encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "initial")

    # Pre-AI uncommitted human edit in middle of orders.sql.
    human_text = base_text.replace("  col_12,", "  col_12 as human_mid,")
    mod.write_text(human_text, encoding="utf-8")

    state = DiffStateManager(repo, cache_dir=cache)
    state.begin_ai_turn(
        ["models/orders.sql", "models/new_model.sql", "models/legacy.sql"],
        prompt="Refactor orders and remove legacy",
    )

    # AI makes two separated hunks in orders.sql, creates new_model.sql, deletes legacy.sql.
    ai_text = human_text.replace("  col_2,", "  col_2 as ai_top,").replace("  col_23,", "  col_23 as ai_bottom,")
    mod.write_text(ai_text, encoding="utf-8")
    (repo / "models" / "new_model.sql").write_text("select 1 as fresh\n", encoding="utf-8")
    gone.unlink()

    diffs = state.finish_ai_turn(["models/orders.sql", "models/new_model.sql", "models/legacy.sql"])
    assert state.mode == DiffMode.AI_REVIEW
    assert state.locked_ai_paths() == {"models/orders.sql", "models/new_model.sql", "models/legacy.sql"}
    assert not state.is_locked("models/orders.sql")
    assert len(diffs["models/orders.sql"].hunks) == 2
    assert diffs["models/new_model.sql"].status == "added"
    assert diffs["models/legacy.sql"].status == "deleted"

    # Follow-up turn keeps refs/ide/ai-base fixed for already-tracked files!
    base_oid = state.shadow.ai_base_commit()
    state.begin_ai_turn(["models/orders.sql"], prompt="Tweak bottom alias")
    assert state.shadow.ai_base_commit() == base_oid

    # Revert individual hunk 0 (top) in orders.sql -> hunk 1 (bottom) remains, human_mid untouched!
    tr1 = state.revert_hunk("models/orders.sql", 0)
    assert not tr1.unlocked
    current = mod.read_text(encoding="utf-8")
    assert "col_2," in current and "ai_top" not in current
    assert "human_mid" in current and "ai_bottom" in current
    assert len(state.file_diff("models/orders.sql").hunks) == 1

    # Revert AI-created file -> deletes from disk.
    state.revert_file("models/new_model.sql")
    assert not (repo / "models" / "new_model.sql").exists()

    # Revert AI-deleted file -> restores exact content from refs/ide/ai-base.
    state.revert_file("models/legacy.sql")
    assert gone.read_text(encoding="utf-8") == "select * from raw.legacy\n"

    # Accept the remaining hunk in orders.sql -> immediately unlocks & transitions to GIT_DIFF!
    tr_final = state.accept_hunk("models/orders.sql", 0)
    assert tr_final.unlocked
    assert tr_final.transitioned_to_git_diff
    assert state.mode == DiffMode.GIT_DIFF
    assert state.is_editable("models/orders.sql")
    assert state.shadow.ai_base_commit() is None
    # Native GIT_DIFF now shows HEAD..working_tree (both human_mid and accepted ai_bottom!).
    git_diff = state.file_diff("models/orders.sql")
    assert git_diff is not None
    diff_added = [ln.text for h in git_diff.hunks for ln in h.lines if ln.kind == "added"]
    assert any("human_mid" in text for text in diff_added)
    assert any("ai_bottom" in text for text in diff_added)


def test_non_git_workspace_supports_full_ai_review_without_creating_dot_git(tmp_path):
    folder = tmp_path / "plain_folder"
    folder.mkdir()
    cache = tmp_path / "cache"
    doc = folder / "query.sql"
    doc.write_text("select 1 as a\nselect 2 as b\n", encoding="utf-8")
    removed = folder / "drop_me.sql"
    removed.write_text("select 'keep'\n", encoding="utf-8")

    state = DiffStateManager(folder, cache_dir=cache)
    assert not state.is_real_git
    assert not (folder / ".git").exists()

    state.begin_ai_turn(["query.sql", "created.sql", "drop_me.sql"], prompt="Edit plain folder")
    assert not (folder / ".git").exists()

    doc.write_text("select 10 as a\nselect 2 as b\n", encoding="utf-8")
    (folder / "created.sql").write_text("select 99\n", encoding="utf-8")
    removed.unlink()
    diffs = state.finish_ai_turn(["query.sql", "created.sql", "drop_me.sql"])
    assert not (folder / ".git").exists()
    assert state.mode == DiffMode.AI_REVIEW
    assert set(diffs.keys()) == {"query.sql", "created.sql", "drop_me.sql"}

    # Revert new + deleted, accept modified.
    state.revert_file("created.sql")
    assert not (folder / "created.sql").exists()
    state.revert_file("drop_me.sql")
    assert removed.read_text(encoding="utf-8") == "select 'keep'\n"
    tr = state.accept_file("query.sql")
    assert tr.transitioned_to_git_diff
    assert state.is_editable("query.sql")
    assert not (folder / ".git").exists()
    # Non-Git folder transitions into SHADOW DIFF showing accepted change vs refs/ide/work-base!
    shadow_diff = state.file_diff("query.sql")
    assert shadow_diff is not None
    assert any("select 10 as a" in ln.text for h in shadow_diff.hunks for ln in h.lines if ln.kind == "added")
    assert "no .git" in state.mode_badge().lower()
    # Resetting shadow baseline checkpoints the current files cleanly without creating .git.
    state.shadow.ensure_work_base(force=True)
    state.refresh()
    assert state.file_diff("query.sql") is None
    assert not (folder / ".git").exists()


def test_external_disk_edit_during_ai_review_warns_and_rediffs(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    cache = tmp_path / "cache"
    f = repo / "model.sql"
    f.write_text("select 1\n", encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "init")

    state = DiffStateManager(repo, cache_dir=cache)
    state.begin_ai_turn(["model.sql"], prompt="Update query")
    f.write_text("select 2\n", encoding="utf-8")
    state.finish_ai_turn(["model.sql"])
    assert not state.external_warnings

    # External formatter modifies locked file on disk.
    f.write_text("SELECT 2\n  -- formatted externally\n", encoding="utf-8")
    changed = state.check_external_edits()
    assert "model.sql" in changed
    assert changed["model.sql"].externally_modified
    assert "model.sql" in state.external_warnings
    with pytest.raises(ExternalEditConflict) as conflict:
        state.revert_file('model.sql')
    assert 'model.sql' in state.locked_ai_paths() and 'formatted externally' in f.read_text(encoding='utf-8')
    state.revert_file('model.sql', confirmation=conflict.value.confirmation)
    assert f.read_text(encoding="utf-8") == "select 1\n"


def test_revert_all_preflights_added_and_recreated_files_and_rechecks_confirmation(tmp_path):
    home = tmp_path / 'plain'
    home.mkdir()
    paths = ['a.sql', 'new.sql', 'old.sql']
    first, new, old = (home / name for name in paths)
    first.write_bytes(b'select 1\n')
    old.write_bytes(b'select 0\n')
    state = DiffStateManager(home, cache_dir=tmp_path / 'cache')
    base = state.begin_ai_turn(paths)
    first.write_bytes(b'select 2\n')
    new.write_bytes(b'select 3\n')
    old.unlink()
    state.finish_ai_turn(paths)
    new.write_bytes(b'select 4\n')
    old.write_bytes(b'select 5\n')
    with pytest.raises(ExternalEditConflict) as blocked:
        state.revert_all()  # No refresh before the destructive operation.
    plan = blocked.value.confirmation
    assert plan.conflicts == ('new.sql', 'old.sql')
    assert first.read_bytes() == b'select 2\n' and new.read_bytes() == b'select 4\n'
    assert old.read_bytes() == b'select 5\n' and state.locked_ai_paths() == set(paths)
    assert state.shadow.ai_base_commit() == base
    with pytest.raises(ShadowGitError):
        state.revert_file('new.sql', confirmation=plan)
    new.write_bytes(b'select 6\n')
    with pytest.raises(ShadowGitError):
        state.revert_all(confirmation=plan)
    assert first.read_bytes() == b'select 2\n' and new.read_bytes() == b'select 6\n'
    assert state.mode == DiffMode.AI_REVIEW and state.shadow.tracked_ai_paths() == tuple(paths)
    with pytest.raises(ExternalEditConflict) as updated:
        state.revert_all()
    change = state.revert_all(confirmation=updated.value.confirmation)
    assert change.reloaded_paths == tuple(paths) and not state.locked_ai_paths()
    assert first.read_bytes() == b'select 1\n' and not new.exists() and old.read_bytes() == b'select 0\n'


def test_confirming_one_hunk_does_not_authorize_other_external_edits(tmp_path):
    repo = _init_repo(tmp_path / 'repo')
    path = repo / 'orders.sql'
    middle = b'-- spacer\n' * 12
    path.write_bytes(b'select 1\n' + middle + b'-- original\n')
    state = DiffStateManager(repo, cache_dir=tmp_path / 'cache')
    state.begin_ai_turn([path.name])
    path.write_bytes(b'select 2\n' + middle + b'-- original\n')
    state.finish_ai_turn([path.name])
    path.write_bytes(b'select 2\n' + middle + b'-- manual\n')
    with pytest.raises(ExternalEditConflict) as blocked:
        state.revert_hunk(path.name, 0)
    with pytest.raises(ShadowGitError):
        state.revert_hunk(path.name, 1, confirmation=blocked.value.confirmation)
    state.revert_hunk(path.name, 0, confirmation=blocked.value.confirmation)
    assert path.read_bytes() == b'select 1\n' + middle + b'-- manual\n'
    assert path.name in state.locked_ai_paths() and path.name in state.external_warnings
    with pytest.raises(ExternalEditConflict):
        state.revert_all()
    assert path.read_bytes().endswith(b'-- manual\n')


def test_revert_all_preserves_intervening_save_and_rolls_back_earlier_file(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / 'repo')
    paths = ['a.sql', 'b.sql']
    first, last = (repo / name for name in paths)
    for target in (first, last):
        target.write_bytes(b'select 1\n')
    state = DiffStateManager(repo, cache_dir=tmp_path / 'cache')
    base = state.begin_ai_turn(paths)
    for target in (first, last):
        target.write_bytes(b'select 2\n')
    state.finish_ai_turn(paths)
    rename = Path.rename

    def race(source, destination):
        if source == last:
            last.write_bytes(b'select 3\n')
        return rename(source, destination)

    monkeypatch.setattr(Path, 'rename', race)
    with pytest.raises(ShadowGitError):
        state.revert_all()
    assert first.read_bytes() == b'select 2\n' and last.read_bytes() == b'select 3\n'
    assert state.shadow.ai_base_commit() == base and state.shadow.tracked_ai_paths() == tuple(paths)
    assert state.mode == DiffMode.AI_REVIEW and state.locked_ai_paths() == set(paths)


def test_follow_up_and_restart_do_not_hide_an_external_save(tmp_path):
    repo = _init_repo(tmp_path / 'repo')
    cache = tmp_path / 'cache'
    path = repo / 'orders.sql'
    path.write_bytes(b'select 1\n')
    state = DiffStateManager(repo, cache_dir=cache)
    state.begin_ai_turn([path.name])
    path.write_bytes(b'select 2\n')
    state.finish_ai_turn([path.name])
    path.write_bytes(b'select 2\n-- manual\n')
    state.begin_ai_turn([path.name])
    path.write_bytes(b'select 3\n-- manual\n')
    state.finish_ai_turn([path.name])

    restarted = DiffStateManager(repo, cache_dir=cache)
    restarted.resume_orphaned_review()
    with pytest.raises(ExternalEditConflict):
        restarted.revert_all()
    assert path.name in restarted.locked_ai_paths() and path.read_bytes() == b'select 3\n-- manual\n'


@pytest.mark.parametrize("real_git", [True, False], ids=["nested-git", "shadow"])
@pytest.mark.parametrize("created", [False, True], ids=["edited", "created"])
def test_restart_retires_last_ai_edit_deleted_by_user(tmp_path, real_git, created):
    root = _init_repo(tmp_path / "repo") if real_git else tmp_path / "plain"
    home = root / "dbt"
    (home / "models").mkdir(parents=True)
    rel = "models/orders.sql"
    model = home / rel
    other = home / "models/sources.yml"
    other.write_bytes(b"version: 2\n")
    if not created:
        model.write_bytes(b"select 1\n")
    if real_git:
        _run_git(root, "add", ".")
        _run_git(root, "commit", "-m", "initial")
    cache = tmp_path / "cache"
    state = DiffStateManager(home, cache_dir=cache)
    state.begin_ai_turn([rel])
    model.write_bytes(b"select 2\n")
    state.finish_ai_turn([rel])
    assert rel in state.locked_ai_paths() and not state.is_locked(rel)
    other.write_bytes(b"version: 2\nsources: []\n")
    model.unlink()
    before = _snapshot_real_git(root) if real_git else None

    restarted = DiffStateManager(home, cache_dir=cache)
    assert restarted.detect_orphaned_review() is None
    assert restarted.shadow.ai_base_commit() is None
    assert not restarted.shadow.meta_path.exists() and not restarted.shadow.temp_index.exists()
    diffs = restarted.refresh()
    assert diffs["models/sources.yml"].status == "modified"
    if created:
        assert rel not in diffs
    else:
        assert diffs[rel].status == "deleted"
    state.refresh()
    assert state.mode == DiffMode.GIT_DIFF and not state.locked_ai_paths()
    assert not model.exists()
    if real_git:
        assert _snapshot_real_git(root) == before
    else:
        assert not (root / ".git").exists() and not (home / ".git").exists()


@pytest.mark.parametrize("operation", ["refresh", "restart", "revert-all", "revert-file"])
def test_user_deletion_is_not_an_ai_deletion_or_a_revert_target(tmp_path, operation):
    home = _init_repo(tmp_path / "repo")
    cache = tmp_path / "cache"
    paths = ["removed.sql", "ai_deleted.sql", "keep.sql"]
    removed, ai_deleted, keep = (home / name for name in paths)
    for name in paths:
        (home / name).write_bytes(b"select 1\n")
    _run_git(home, "add", ".")
    _run_git(home, "commit", "-m", "initial")
    state = DiffStateManager(home, cache_dir=cache)
    state.begin_ai_turn(paths)
    removed.write_bytes(b"select 2\n")
    ai_deleted.unlink()
    keep.write_bytes(b"select 3\n")
    state.finish_ai_turn(paths)
    removed.unlink()

    if operation == "revert-all":
        # No polling, editor redraw or restart before the destructive action.
        assert set(state.revert_all().reloaded_paths) == {"ai_deleted.sql", "keep.sql"}
        assert not removed.exists() and ai_deleted.read_bytes() == keep.read_bytes() == b"select 1\n"
        return
    if operation == "restart":
        state = DiffStateManager(home, cache_dir=cache)
        orphan = state.detect_orphaned_review()
        assert orphan and set(orphan.paths) == {"ai_deleted.sql", "keep.sql"}
        state.resume_orphaned_review()
    elif operation == "revert-file":
        state.revert_file("removed.sql")
    else:
        state.refresh()
    assert not removed.exists() and not ai_deleted.exists()
    assert state.locked_ai_paths() == {"ai_deleted.sql", "keep.sql"}
    assert state.file_diff("ai_deleted.sql").status == "deleted"
    assert not state.external_warnings
    # A human replacement at the old name must not inherit the old review.
    removed.write_bytes(b"select 42\n")
    restarted = DiffStateManager(home, cache_dir=cache)
    restarted.resume_orphaned_review()
    assert not restarted.is_locked("removed.sql")
    restarted.revert_all()
    assert removed.read_bytes() == b"select 42\n"
    assert ai_deleted.read_bytes() == keep.read_bytes() == b"select 1\n"


def test_gitignore_binary_files_renames_and_crash_recovery(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    cache = tmp_path / "cache"
    (repo / ".gitignore").write_text("*.secret\n", encoding="utf-8")
    (repo / "keep.sql").write_text("select 1\n", encoding="utf-8")
    (repo / "old_name.sql").write_text("select 'rename me' as col\n" * 4, encoding="utf-8")
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02PNG\x00data")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "init")

    # Binary file modified by AI -> file-level Accept/Revert, no inline hunks.
    state = DiffStateManager(repo, cache_dir=cache)
    (repo / "ignored.secret").write_text("should be skipped\n", encoding="utf-8")
    state.begin_ai_turn(["ignored.secret", "blob.bin", "keep.sql"], prompt="Update assets")
    (repo / "blob.bin").write_bytes(b"\x00\x09\x08NEW\x00bin")
    (repo / "keep.sql").write_text("select 42\n", encoding="utf-8")
    diffs = state.finish_ai_turn(["ignored.secret", "blob.bin", "keep.sql"])
    assert "ignored.secret" not in diffs
    assert diffs["blob.bin"].binary and diffs["blob.bin"].hunks == ()
    assert "keep.sql" in diffs

    # Simulate crash & fresh restart: detect orphaned refs/ide/ai-base!
    restarted = DiffStateManager(repo, cache_dir=cache)
    orphan = restarted.detect_orphaned_review()
    assert orphan is not None
    assert set(orphan.paths) == {"blob.bin", "keep.sql"}
    assert orphan.prompt == "Update assets"
    restarted.resume_orphaned_review()
    assert restarted.mode == DiffMode.AI_REVIEW
    # Revert binary file restores exact bytes.
    restarted.revert_file("blob.bin")
    assert (repo / "blob.bin").read_bytes() == b"\x00\x01\x02PNG\x00data"
    restarted.accept_all()
    restarted.cleanup()
    assert not restarted.shadow.temp_index.exists()
    assert not restarted.shadow.read_index.exists()

    # Rename detection in GIT_DIFF and BRANCH_COMPARE.
    _run_git(repo, "checkout", "-b", "feature")
    (repo / "old_name.sql").unlink()
    (repo / "new_name.sql").write_text("select 'rename me' as col\n" * 4, encoding="utf-8")
    _run_git(repo, "add", "old_name.sql", "new_name.sql")
    _run_git(repo, "commit", "-m", "rename")

    # Make dirty uncommitted edits in working tree BEFORE running BRANCH_COMPARE!
    (repo / "keep.sql").write_text("select 'dirty local edit'\n", encoding="utf-8")
    before = _snapshot_real_git(repo)
    comp = restarted.enter_branch_compare("main", "feature", three_dot=True)
    assert comp.label == "main...feature"
    assert restarted.mode == DiffMode.BRANCH_COMPARE
    assert not restarted.is_editable("new_name.sql")
    # Dirty local edit in keep.sql MUST NOT leak into BRANCH_COMPARE!
    assert {f.path for f in comp.files} == {"new_name.sql"}
    assert comp.files[0].status == "renamed"
    assert comp.files[0].old_path == "old_name.sql"
    # Working tree and git state completely untouched!
    assert _snapshot_real_git(repo) == before
    assert (repo / "keep.sql").read_text(encoding="utf-8") == "select 'dirty local edit'\n"


def test_branch_compare_three_dot_vs_two_dot_and_inline_projection(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    cache = tmp_path / "cache"
    (repo / "shared.sql").write_text("select 1\n", encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "base")

    # Feature branch changes feature.sql.
    _run_git(repo, "checkout", "-b", "pr-branch")
    (repo / "feature.sql").write_text("select 'pr'\n", encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "pr work")

    # Main advances independently with main_only.sql.
    _run_git(repo, "checkout", "main")
    (repo / "main_only.sql").write_text("select 'main'\n", encoding="utf-8")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "main work")

    state = DiffStateManager(repo, cache_dir=cache)
    # 3-dot merge-base (GitHub PR style): shows ONLY feature.sql introduced by pr-branch!
    three = state.enter_branch_compare("main", "pr-branch", three_dot=True)
    assert [f.path for f in three.files] == ["feature.sql"]
    assert three.label == "main...pr-branch"

    # 2-dot direct tree diff: shows BOTH feature.sql and deleted main_only.sql!
    two = state.enter_branch_compare("main", "pr-branch", three_dot=False)
    assert {f.path for f in two.files} == {"feature.sql", "main_only.sql"}
    assert two.label == "main..pr-branch"

    # Inline projection maps hunks cleanly to added/removed lines.
    proj = file_diff_to_inline_changes(three.files[0])
    assert proj is not None and proj.added == frozenset({0})


def test_revert_git_hunk_and_subdirectory_dbt_project_prefix(tmp_path):
    repo = _init_repo(tmp_path / "monorepo")
    cache = tmp_path / "cache"
    dbt_dir = repo / "analytics"
    (dbt_dir / "models").mkdir(parents=True)
    m = dbt_dir / "models" / "stg.sql"
    base = "select\n" + "\n".join(f"  c{i}," for i in range(1, 20)) + "\nfrom src\n"
    m.write_text(base, encoding="utf-8", newline="\n")
    (repo / "README.md").write_text("root readme\n", encoding="utf-8", newline="\n")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "monorepo init")

    state = DiffStateManager(dbt_dir, cache_dir=cache)
    assert state.shadow.project_prefix == "analytics/"

    # Modify two hunks in subdirectory dbt model via AI, then accept all and revert one Git hunk!
    state.begin_ai_turn(["models/stg.sql"], prompt="Edit nested dbt project")
    edited = base.replace("  c2,", "  c2 as two,").replace("  c18,", "  c18 as eighteen,")
    m.write_text(edited, encoding="utf-8", newline="\n")
    diffs = state.finish_ai_turn(["models/stg.sql"])
    assert "models/stg.sql" in diffs and len(diffs["models/stg.sql"].hunks) == 2

    # Accept hunk 0 -> 1 hunk remains; accept remaining -> transitions to GIT_DIFF.
    tr0 = state.accept_hunk("models/stg.sql", 0)
    assert not tr0.unlocked and len(state.file_diff("models/stg.sql").hunks) == 1
    tr1 = state.accept_hunk("models/stg.sql", 0)
    assert tr1.unlocked and tr1.transitioned_to_git_diff
    assert state.mode == DiffMode.GIT_DIFF
    assert "README.md" not in state.all_diffs()

    # Revert Git hunk 0 in GIT_DIFF mode -> restores c2 while keeping c18 as eighteen!
    state.revert_git_hunk("models/stg.sql", 0)
    after = m.read_text(encoding="utf-8")
    assert "  c2," in after and "c2 as two" not in after
    assert "c18 as eighteen" in after


def test_initialize_git_repository_creates_repo_gitignore_and_initial_commit(tmp_path):
    project = tmp_path / "analytics"
    (project / "models").mkdir(parents=True)
    (project / "target").mkdir()
    (project / "models" / "stg_orders.sql").write_text("select 1 as id\n", encoding="utf-8", newline="\n")
    (project / "target" / "compiled.sql").write_text("select 1\n", encoding="utf-8")
    (project / ".env").write_text("SECRET=do_not_commit\n", encoding="utf-8")

    result = initialize_git_repository(project, initial_branch="main", create_initial_commit=True, create_gitignore=True)
    assert result.root == project.resolve()
    assert result.branch == "main"
    assert result.initial_commit is not None
    assert result.created_gitignore
    assert (project / ".git").exists()
    assert (project / ".gitignore").is_file()

    # Tracked files include models/stg_orders.sql & .gitignore, NEVER target/ or .env!
    tracked = set(_run_git(project, "ls-files").splitlines())
    assert "models/stg_orders.sql" in tracked
    assert ".gitignore" in tracked
    assert "target/compiled.sql" not in tracked
    assert ".env" not in tracked

    # Re-initializing an existing Git repository refuses safely.
    with pytest.raises(ShadowGitError, match="already inside a Git repository"):
        initialize_git_repository(project)

    # Invalid branch names fail cleanly before touching disk.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    with pytest.raises(ShadowGitError, match="Invalid branch name"):
        initialize_git_repository(fresh, initial_branch="bad branch")
    assert not (fresh / ".git").exists()


def test_initialize_git_repository_preserves_existing_gitignore_and_reports_missing_git(tmp_path, monkeypatch):
    import datapug.shadow_git as shadow_git_mod

    # Missing git executable raises a clear user-facing error and touches nothing.
    plain = tmp_path / "no_git_installed"
    plain.mkdir()
    monkeypatch.setattr(shadow_git_mod.shutil, "which", lambda cmd: None)
    with pytest.raises(ShadowGitError, match="Git is not installed"):
        initialize_git_repository(plain)
    assert not (plain / ".git").exists()
    assert not (plain / ".gitignore").exists()
    monkeypatch.undo()

    # Existing .gitignore is never overwritten.
    custom = tmp_path / "custom_ignore"
    custom.mkdir()
    (custom / ".gitignore").write_text("custom_secret.txt\n", encoding="utf-8", newline="\n")
    (custom / "model.sql").write_text("select 1\n", encoding="utf-8", newline="\n")
    result = initialize_git_repository(custom, initial_branch="dev", create_initial_commit=True, create_gitignore=True)
    assert not result.created_gitignore
    assert result.branch == "dev"
    assert (custom / ".gitignore").read_text(encoding="utf-8") == "custom_secret.txt\n"


def test_loose_object_tree_updates_pass_git_fsck_strict_with_canonical_sorting_and_crlf(tmp_path):
    """Loose-object tree/commit/hunk fast paths must produce git-fsck-strict objects."""
    repo = _init_repo(tmp_path / "repo")
    cache = tmp_path / "cache"
    # Names specifically chosen around '/' (0x2f) to test canonical Git tree sort order:
    # '-' (0x2d) < '.' (0x2e) < '/' (0x2f, dir 'a/') < '_' (0x5f).
    (repo / "a").mkdir()
    (repo / "a-b.sql").write_bytes(b"select 1\n")
    (repo / "a.sql").write_bytes(b"select 2\n")
    (repo / "a" / "nested.sql").write_bytes(b"select 3\n")
    (repo / "a_b.sql").write_bytes(b"select 4\n")
    crlf_file = repo / "crlf.sql"
    crlf_base = (
        b"\xef\xbb\xbf-- header\r\n"
        + b"".join(f"  col_{i},\r\n".encode() for i in range(1, 20))
        + b"from raw.orders"  # deliberate no trailing newline
    )
    crlf_file.write_bytes(crlf_base)
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "init")

    state = DiffStateManager(repo, cache_dir=cache)
    state.begin_ai_turn(["a/nested.sql", "crlf.sql"], prompt="Turn 1")
    (repo / "a" / "nested.sql").write_bytes(b"select 30\n")
    crlf_ai = crlf_base.replace(b"-- header\r\n", b"-- header v2\r\n").replace(
        b"from raw.orders", b"from raw.orders_v2"
    )
    crlf_file.write_bytes(crlf_ai)
    diffs = state.finish_ai_turn(["a/nested.sql", "crlf.sql"])
    assert len(diffs["crlf.sql"].hunks) == 2
    _run_git(repo, "fsck", "--full", "--strict")

    # Follow-up turn adds a new nested directory & deletes an existing file in a/
    state.begin_ai_turn(["a/sub/brand_new.sql", "a-b.sql"], prompt="Turn 2")
    (repo / "a" / "sub").mkdir()
    (repo / "a" / "sub" / "brand_new.sql").write_bytes(b"select 'new'\n")
    (repo / "a-b.sql").unlink()
    diffs = state.finish_ai_turn(["a/sub/brand_new.sql", "a-b.sql"])
    assert set(diffs) == {"a/nested.sql", "crlf.sql", "a/sub/brand_new.sql", "a-b.sql"}
    _run_git(repo, "fsck", "--full", "--strict")

    # Accept hunk 0 on CRLF+BOM+no-trailing-newline file (in-memory forward patch + loose tree update)
    tr0 = state.accept_hunk("crlf.sql", 0)
    assert not tr0.unlocked
    crlf_diff = state.file_diff("crlf.sql")
    assert crlf_diff is not None and len(crlf_diff.hunks) == 1
    _run_git(repo, "fsck", "--full", "--strict")

    # Revert remaining hunk 0 on CRLF file (in-memory reverse patch) -> preserves accepted hunk 0 & exact bytes!
    tr1 = state.revert_hunk("crlf.sql", 0)
    assert tr1.unlocked
    assert crlf_file.read_bytes() == crlf_base.replace(b"-- header\r\n", b"-- header v2\r\n")
    _run_git(repo, "fsck", "--full", "--strict")

    # Accept remaining files one by one down to the last file (fast clear path)
    state.accept_file("a/nested.sql")
    _run_git(repo, "fsck", "--full", "--strict")
    state.accept_file("a/sub/brand_new.sql")
    _run_git(repo, "fsck", "--full", "--strict")
    tr_last = state.accept_file("a-b.sql")
    assert tr_last.transitioned_to_git_diff
    assert state.shadow.ai_base_commit() is None
    _run_git(repo, "fsck", "--full", "--strict")


def test_packed_objects_and_packed_refs_work_transparently_including_oversized_blob_guard(tmp_path):
    """After git gc + pack-refs (zero loose objects/refs), batch cat-file/ls-tree handles everything."""
    repo = _init_repo(tmp_path / "repo")
    cache = tmp_path / "cache"
    (repo / "models").mkdir()
    (repo / "models" / "m1.sql").write_text("select\n  1 as a,\n  2 as b\n" + "  3 as c,\n" * 15 + "  4 as d\n", encoding="utf-8", newline="\n")
    (repo / "models" / "m2.sql").write_text("select 2 as x\n", encoding="utf-8", newline="\n")
    (repo / "huge.bin").write_bytes(b"X" * (2 * 1024 * 1024 + 64))
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "packed init")
    _run_git(repo, "gc", "--prune=now")
    _run_git(repo, "pack-refs", "--all", "--prune")

    state = DiffStateManager(repo, cache_dir=cache)
    head = state.shadow.head_commit()
    assert head is not None
    # Batch read packed blobs cleanly
    texts = state.shadow.show_ref_files(head, ["models/m1.sql", "models/m2.sql", "models/missing.sql"])
    assert texts["models/m1.sql"] is not None and "1 as a" in texts["models/m1.sql"]
    assert texts["models/m2.sql"] == "select 2 as x\n"
    assert texts["models/missing.sql"] is None

    # Oversized packed blob must be rejected before loading into memory
    with pytest.raises(ShadowGitError, match="exceeds the 2 MiB limit"):
        state.shadow.show_ref_file(head, "huge.bin")

    # Full AI review lifecycle on packed HEAD objects passes git fsck --strict
    state.begin_ai_turn(["models/m1.sql", "models/m2.sql"], prompt="Edit packed")
    m1_after = (repo / "models" / "m1.sql").read_text(encoding="utf-8").replace("1 as a", "10 as a").replace("4 as d", "40 as d")
    (repo / "models" / "m1.sql").write_text(m1_after, encoding="utf-8", newline="\n")
    (repo / "models" / "m2.sql").write_text("select 20 as x\n", encoding="utf-8", newline="\n")
    diffs = state.finish_ai_turn(["models/m1.sql", "models/m2.sql"])
    assert set(diffs) == {"models/m1.sql", "models/m2.sql"}
    assert len(diffs["models/m1.sql"].hunks) == 2
    state.accept_hunk("models/m1.sql", 0)
    state.revert_all()
    assert "10 as a" in (repo / "models" / "m1.sql").read_text(encoding="utf-8")
    assert "4 as d" in (repo / "models" / "m1.sql").read_text(encoding="utf-8")
    assert (repo / "models" / "m2.sql").read_text(encoding="utf-8") == "select 2 as x\n"
    _run_git(repo, "fsck", "--full", "--strict")


def test_ai_review_operations_scale_in_o1_git_subprocesses(tmp_path, monkeypatch):
    """Multi-file AI turn, diff, accept, revert, and lineage analysis must not spawn O(N) git processes."""
    from datapug_dbt.dbt_files import DbtFiles
    from datapug_dbt.dbt_index import DbtIndex
    from datapug_dbt.lineage_diff import analyze_lineage_diff

    repo = _init_repo(tmp_path / "repo")
    cache = tmp_path / "cache"
    (repo / "models").mkdir()
    (repo / "dbt_project.yml").write_text("name: scale_test\nversion: '1.0'\nmodel-paths: ['models']\n", encoding="utf-8", newline="\n")
    paths: list[str] = []
    for i in range(12):
        rel = f"models/m_{i:02d}.sql"
        body = f"-- header {i}\n" + "\n".join(f"  c{j}," for j in range(15)) + f"\nselect {i}\n"
        (repo / rel).write_text(body, encoding="utf-8", newline="\n")
        paths.append(rel)
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "init 12 models")

    calls: list[str] = []
    orig_exec = ShadowGit._exec
    orig_batch = ShadowGit._exec_cat_file_batch

    def counted_exec(self, *args, **kwargs):
        calls.append(args[0] if args else "?")
        return orig_exec(self, *args, **kwargs)

    def counted_batch(self, *args, **kwargs):
        calls.append("cat-file-batch")
        return orig_batch(self, *args, **kwargs)

    monkeypatch.setattr(ShadowGit, "_exec", counted_exec)
    monkeypatch.setattr(ShadowGit, "_exec_cat_file_batch", counted_batch)

    state = DiffStateManager(repo, cache_dir=cache)
    index = DbtIndex(DbtFiles(repo), {})

    calls.clear()
    state.begin_ai_turn(paths, prompt="Edit 12 models")
    assert len(calls) <= 5, f"begin_ai_turn spawned too many git calls: {calls}"

    for rel in paths:
        fp = repo / rel
        txt = fp.read_text(encoding="utf-8")
        fp.write_text(txt.replace("-- header", "-- updated").replace("select ", "select 100 + "), encoding="utf-8", newline="\n")

    calls.clear()
    diffs = state.finish_ai_turn(paths)
    assert len(diffs) == 12
    assert len(calls) <= 2, f"finish_ai_turn spawned too many git calls: {calls}"

    calls.clear()
    assert len(state.shadow.diff_ai_review()) == 12
    assert len(calls) == 0, f"warm diff_ai_review should use 0 git calls, got: {calls}"

    calls.clear()
    report = analyze_lineage_diff(state, index=index)
    assert report.modified_count == 12
    assert len(calls) == 0, f"analyze_lineage_diff on loose ai-base should use 0 git calls, got: {calls}"

    calls.clear()
    tr = state.accept_hunk(paths[0], 0)
    assert not tr.unlocked
    assert len(calls) <= 3, f"accept_hunk spawned too many git calls: {calls}"

    calls.clear()
    tr2 = state.revert_hunk(paths[0], 0)
    assert tr2.unlocked
    assert len(calls) <= 1, f"revert_hunk spawned too many git calls: {calls}"



