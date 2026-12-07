"""Checkout upgrade integration tests: all transport is local, with private Git state."""

import os
import subprocess

import pytest

from datapug import upgrade_checkout as upgrade


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.upper().startswith("GIT_"):
            monkeypatch.delenv(key)
    for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")


@pytest.fixture
def installation(repo, tmp_path, monkeypatch):
    source, git = repo
    (source / "pyproject.toml").write_text('[project]\nname = "datapug"\n')
    (source / "datapug").mkdir()
    (source / "datapug" / "upgrade_checkout.py").write_text("# installed code\n")
    git("add", ".")
    git("commit", "-qm", "base")
    installed = tmp_path / "installed clone"
    subprocess.run(["git", "clone", "-q", "--origin", "distribution", str(source), str(installed)],
                   cwd=tmp_path, check=True, timeout=10)
    git("branch", "-m", "my-branch", cwd=installed)
    (source / "release").write_bytes(b"new release\n")
    git("add", "release")
    git("commit", "-qm", "upgrade")
    monkeypatch.setattr(upgrade, "__file__", str(installed / "datapug" / "upgrade_checkout.py"))
    return installed, git


def test_fast_forward_loaded_checkout_from_unrelated_repo(installation, tmp_path, monkeypatch):
    installed, git = installation
    unrelated = tmp_path / "dbt-project"
    unrelated.mkdir()
    git("init", "-q", "-b", "other", cwd=unrelated)
    (unrelated / "model.sql").write_bytes(b"select 1")
    git("add", ".", cwd=unrelated)
    git("commit", "-qm", "dbt model", cwd=unrelated)
    other_head = git("rev-parse", "HEAD", cwd=unrelated)
    (unrelated / "model.sql").write_bytes(b"select 2")
    monkeypatch.chdir(unrelated)
    for key, path in {"GIT_DIR": unrelated / ".git", "GIT_WORK_TREE": unrelated,
                      "GIT_COMMON_DIR": unrelated / ".git", "GIT_INDEX_FILE": unrelated / ".git/index"}.items():
        monkeypatch.setenv(key, str(path))
    root = upgrade.checkout_root()
    assert root == installed
    assert upgrade.pull_checkout(root) == 0
    assert upgrade.pull_checkout(root) == 0
    assert git("rev-parse", "HEAD", cwd=installed) == git("rev-parse", "trunk")
    assert git("branch", "--show-current", cwd=installed).strip() == b"my-branch"
    assert (installed / "release").read_bytes() == b"new release\n"
    assert git("rev-parse", "HEAD", cwd=unrelated) == other_head
    assert git("show", ":model.sql", cwd=unrelated) == b"select 1"
    assert (unrelated / "model.sql").read_bytes() == b"select 2"


def test_linked_worktree_updates_only_its_branch(installation, tmp_path, monkeypatch):
    installed, git = installation
    linked = tmp_path / "linked"
    git("worktree", "add", "-q", "--track", "-b", "linked", str(linked), "distribution/trunk", cwd=installed)
    old_head = git("rev-parse", "HEAD", cwd=installed)
    monkeypatch.setattr(upgrade, "__file__", str(linked / "datapug" / "upgrade_checkout.py"))
    assert (linked / ".git").is_file()
    root = upgrade.checkout_root()
    assert root == linked
    assert upgrade.pull_checkout(root) == 0
    assert git("rev-parse", "HEAD", cwd=linked) == git("rev-parse", "trunk")
    assert git("rev-parse", "HEAD", cwd=installed) == old_head
    assert not (installed / "release").exists()


def test_wheel_inside_checkout_is_not_its_owner(installation, monkeypatch):
    installed, _ = installation
    package = installed / ".venv" / "site-packages" / "datapug"
    package.mkdir(parents=True)
    module = package / "upgrade_checkout.py"
    module.touch()
    monkeypatch.chdir(installed)
    monkeypatch.setattr(upgrade, "__file__", str(module))
    assert upgrade.checkout_root() is None


def test_unrelated_manifest_is_not_datapug(installation):
    installed, _ = installation
    (installed / "pyproject.toml").write_text('[project]\nname = "other"\n')
    assert upgrade.checkout_root() is None


@pytest.mark.parametrize("change", ["untracked", "unstaged", "staged"])
def test_dirty_checkout_refused_before_fetch(installation, change, capsys):
    installed, git = installation
    path = installed / ("new.sql" if change == "untracked" else "datapug/upgrade_checkout.py")
    path.write_bytes(b"local edit\n")
    if change == "staged":
        git("add", "-u", cwd=installed)
    git("config", "status.showUntrackedFiles", "no", cwd=installed)
    before = git("status", "--porcelain", "-u", cwd=installed)
    head = git("rev-parse", "HEAD", cwd=installed)
    assert upgrade.pull_checkout(installed) != 0
    assert "local changes" in capsys.readouterr().err
    assert git("rev-parse", "HEAD", cwd=installed) == head
    assert git("rev-parse", "distribution/trunk", cwd=installed) == head
    assert git("status", "--porcelain", "-u", cwd=installed) == before
    assert path.read_bytes() == b"local edit\n"


@pytest.mark.parametrize("detached", [True, False], ids=["detached", "no-upstream"])
def test_missing_branch_or_upstream_does_not_fetch(installation, detached, capsys):
    installed, git = installation
    if detached:
        git("switch", "--detach", cwd=installed)
    else:
        git("branch", "--unset-upstream", cwd=installed)
    head = git("rev-parse", "HEAD", cwd=installed)
    assert upgrade.pull_checkout(installed) != 0
    assert ("detached HEAD" if detached else "upstream") in capsys.readouterr().err
    assert git("rev-parse", "distribution/trunk", cwd=installed) == head
    assert git("rev-parse", "HEAD", cwd=installed) == head
    assert git("branch", "--show-current", cwd=installed).strip() == (b"" if detached else b"my-branch")


def test_divergence_never_rebases_or_merges_local_history(installation):
    installed, git = installation
    (installed / "local.sql").write_bytes(b"select 1")
    git("add", ".", cwd=installed)
    git("commit", "-qm", "keep my commit", cwd=installed)
    git("config", "pull.rebase", "true", cwd=installed)
    local = git("rev-parse", "HEAD", cwd=installed)
    assert upgrade.pull_checkout(installed) != 0
    assert git("rev-parse", "HEAD", cwd=installed) == local
    assert (installed / "local.sql").read_bytes() == b"select 1"
    assert not (installed / "release").exists()


def test_git_not_installed_is_actionable(installation, tmp_path, monkeypatch, capsys):
    installed, _ = installation
    monkeypatch.setenv("PATH", str(tmp_path))
    assert upgrade.pull_checkout(installed) != 0
    assert "Git is on PATH" in capsys.readouterr().err


def test_project_is_not_an_implicit_tool_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    candidate = tmp_path / ("uv.exe" if os.name == "nt" else "uv")
    candidate.touch(mode=0o755)
    monkeypatch.setenv("PATH", "." + os.pathsep)
    assert upgrade.path_executable("uv") is None
    monkeypatch.setenv("PATH", str(tmp_path))
    assert upgrade.path_executable("uv") == str(candidate)
