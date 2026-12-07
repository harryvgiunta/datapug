"""Locate and fast-forward the checkout containing the running DataPug package."""

import os
import subprocess
import sys
import tomllib
from pathlib import Path


# Repository-local overrides can be inherited from a Git hook or another worktree.
# Leave transport, credential, proxy and user configuration settings intact.
_LOCAL_GIT_ENV = {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_IMPLICIT_WORK_TREE", "GIT_PREFIX",
    "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH", "GIT_NAMESPACE", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE",
    "GIT_REPLACE_REF_BASE", "GIT_NO_REPLACE_OBJECTS", "GIT_CONFIG", "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
}


def git_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key.upper() not in _LOCAL_GIT_ENV}


def path_executable(name: str) -> str | None:
    """Look only in absolute PATH entries, never implicitly in the current dbt project."""
    filename = f"{name}.exe" if os.name == "nt" else name
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"') if os.name == "nt" else entry)
        if directory.is_absolute():
            executable = directory / filename
            if executable.is_file() and os.access(executable, os.X_OK):
                return str(executable)
    return None


def checkout_root() -> Path | None:
    """Recognize the DataPug source layout, never a repository above it or the cwd."""
    package = Path(__file__).resolve().parent
    root = package.parent
    marker = root / ".git"
    if package.name != "datapug" or not (marker.is_dir() or marker.is_file()):
        return None
    try:
        with (root / "pyproject.toml").open("rb") as manifest:
            project = tomllib.load(manifest).get("project")
    except (OSError, ValueError):
        return None
    return root if isinstance(project, dict) and project.get("name") == "datapug" else None


def _error(message: str) -> int:
    print(f"DataPug upgrade: {message}", file=sys.stderr)
    return 1


def pull_checkout(root: Path) -> int:
    """Pull only the current branch's upstream, without changing branches or stashing."""
    executable = path_executable("git")
    if executable is None:
        return _error("check that Git is on PATH before updating a checkout.")
    env = git_environment()

    def git(*args: str, stream: bool = False, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        # Pin the gitdir as well as cwd: Git must not fall back to a parent repository.
        return subprocess.run(
            [executable, f"--git-dir={root / '.git'}", *args], cwd=root, env=env,
            stdout=None if stream else subprocess.PIPE, check=check,
        )

    try:
        root = root.resolve(strict=True)
        top = git("rev-parse", "--show-toplevel").stdout.removesuffix(b"\n")
        if Path(os.fsdecode(top)).resolve() != root:
            return _error(f"Git's working tree does not match {root}; check its Git configuration.")
        if not git("branch", "--show-current").stdout.strip():
            return _error(f"detached HEAD in {root}; switch to the branch you want to update.")
        if git("status", "--porcelain=v1", "--untracked-files=normal", "--ignore-submodules=none").stdout:
            return _error(f"local changes in {root}; review `git status` and commit or stash them first.")
        if git("rev-parse", "--verify", "--quiet", "@{upstream}", check=False).returncode:
            return _error(f"no usable upstream in {root}; fetch or configure the current branch's upstream first.")
        git("pull", "--ff-only", "--no-rebase", "--no-autostash", "--no-recurse-submodules", stream=True)
    except subprocess.CalledProcessError:
        return _error(f"Git could not fast-forward {root}; review the Git output and branch status before retrying.")
    except OSError as exc:
        return _error(f"could not run Git in {root}: {exc}. Check that Git is on PATH and the checkout is accessible.")
    return 0
