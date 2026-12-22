"""Local Git status, safe branch creation and file previews for the active project."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from difflib import unified_diff
from pathlib import Path
from threading import Timer
from time import monotonic, time

from datapug.fs import (
    ProjectError as DbtError,
    _CONTROL_FILES,
    _EDITABLE,
    _EXCLUDED,
    _FILE_LIMIT,
    _FilePublisher,
    _is_secret_file,
    _linked,
    _relative,
    _safe_root,
    open_project_files,
)
from datapug.process import _WindowsJob
from datapug.line_patch import changed_ranges


@dataclass(frozen=True)
class GitChange:
    xy: str
    path: str
    original: str = ""
    submodule: bool = False
    index_oid: str = ""
    index_mode: str = ""
    head_oid: str = ""
    head_mode: str = ""
    similarity: int = 0

    @property
    def conflict(self) -> bool:
        return self.xy in {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}

    @property
    def staged(self) -> bool:
        return self.xy != "??" and self.xy[0] != " " and not self.conflict

    @property
    def unstaged(self) -> bool:
        return self.xy[1] != " " or self.conflict


@dataclass(frozen=True)
class GitStatus:
    root: Path
    branch: str
    changes: tuple[GitChange, ...]
    home: Path | None = None
    head: str = ""
    ref: str = ""
    worktree_id: tuple[int, int, int] | None = None
    upstream: str = ""
    remote: str = ""
    remotes: tuple[str, ...] = ()
    ahead: int | None = None
    behind: int | None = None
    fetch_freshness: float | None = None

    def project_path(self, path: str) -> str:
        full = self.root / path
        home = self.home or self.root
        return full.relative_to(home).as_posix() if full.is_relative_to(home) else ""

    def project_file(self, change: GitChange) -> bool:
        """Path-only eligibility; Add also checks filesystem boundaries."""
        if change.submodule or change.conflict or change.index_mode == "120000":
            return False
        for name in (change.path, change.original) if change.original else (change.path,):
            try:
                rel = _relative(self.project_path(name))
            except DbtError:
                return False
            if (_is_secret_file(rel, companion=True) or rel.name.casefold() == ".user.yml"
                    or any(part.casefold() in {".git", ".dbt", ".ssh", ".aws", ".gnupg", "target", "logs",
                                              "dbt_packages", "dbt_modules", "node_modules", ".venv", "__pycache__"}
                           for part in rel.parts[:-1])):
                return False
        return True


@dataclass(frozen=True)
class GitBranch:
    name: str
    current: bool = False
    remote: bool = False
    upstream: str = ""


@dataclass(frozen=True)
class GitOpResult:
    ok: bool
    message: str
    output: str = ""
    diverged: bool = False
    needs_interactive: bool = False


@dataclass(frozen=True)
class PrHostCli:
    kind: str  # "gh" or "glab"
    executable: str
    remote_url: str = ""


@dataclass(frozen=True)
class PrCheck:
    name: str
    status: str
    conclusion: str = ""
    url: str = ""


@dataclass(frozen=True)
class PrStatusReport:
    host: str
    number: str
    title: str
    url: str
    state: str
    draft: bool = False
    merge_state: str = ""
    checks: tuple[PrCheck, ...] = ()
    summary: str = ""


@dataclass(frozen=True)
class PrResult:
    host: str
    url: str
    message: str
    output: str = ""
    already_exists: bool = False


_STATUS_LIMIT = 1024 * 1024
_PATCH_LIMIT = 128 * 1024
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@:]+):([^/\s@]+)@")
_HTTP_TOKEN_URL_RE = re.compile(r"(https?://)([^/\s@:]+)@")
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _sanitize_remote_url(raw: str) -> str:
    url = _URL_CRED_RE.sub(r"\1***:***@", raw.strip())
    url = _HTTP_TOKEN_URL_RE.sub(r"\1***@", url)
    return "".join(c if c.isprintable() else " " for c in url).strip()


def _sanitize_cli_output(raw: bytes, *, max_chars: int = 8192) -> str:
    text = raw.decode("utf-8", errors="replace")
    text = _ANSI_RE.sub("", text)
    text = _URL_CRED_RE.sub(r"\1***:***@", text)
    text = _HTTP_TOKEN_URL_RE.sub(r"\1***@", text)
    cleaned = "".join(c if (c.isprintable() or c in "\r\n\t") else " " for c in text).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "\n… (output truncated)"
    return cleaned


def format_fetch_freshness(timestamp: float | None, *, now: float | None = None) -> str:
    """Human-readable age of the last Git fetch (from FETCH_HEAD mtime)."""
    if timestamp is None:
        return "never fetched"
    ref_now = time() if now is None else now
    age = max(0, int(ref_now - timestamp))
    if age < 60:
        return "fetched just now"
    if age < 3600:
        return f"fetched {age // 60}m ago"
    if age < 86400:
        return f"fetched {age // 3600}h ago"
    return f"fetched {age // 86400}d ago"


_NETWORK_GIT_COMMANDS = frozenset({"fetch", "pull", "push", "clone", "ls-remote", "submodule"})
_PREPARE_STATUS_CACHE: dict[str, tuple[tuple[bytes, bytes, tuple[str, ...]], tuple[str, ...]]] = {}
_PREPARE_STATUS_CACHE_LIMIT = 32


def _repo_status_cache_key(root: Path) -> tuple[bytes, bytes, tuple[str, ...]] | None:
    """Return a cryptographic stamp of .git/config + .git/index when safe to cache prepare_status."""
    git_dir = root / ".git"
    try:
        if not git_dir.is_dir() or _linked(git_dir):
            return None
        cfg = git_dir / "config"
        if not cfg.is_file() or _linked(cfg) or cfg.stat().st_size > 65_536:
            return None
        cfg_bytes = cfg.read_bytes()
        if b"[include" in cfg_bytes.lower():
            return None
        idx = git_dir / "index"
        if idx.is_file() and not _linked(idx):
            size = idx.stat().st_size
            if size < 20:
                return None
            with idx.open("rb") as fh:
                fh.seek(-20, os.SEEK_END)
                idx_sig = fh.read(20)
        else:
            idx_sig = b""
        env_sig = tuple(
            f"{k}={os.environ.get(k, '')}"
            for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM", "HOME", "USERPROFILE", "XDG_CONFIG_HOME")
        )
        return (cfg_bytes, idx_sig, env_sig)
    except OSError:
        return None


class _UserGit:
    """User-initiated Git/host-CLI runner preserving real hooks, auth, credential helpers, and signing."""

    def __init__(self, executable: str, *, timeout: float = 45.0) -> None:
        self.executable = executable
        self.timeout = timeout
        # Preserve SSH agent, GPG signing, credential helper, and user config.
        # Strip only repo-override vars that could redirect to an unrelated repo.
        self.env = {
            k: v for k, v in os.environ.items()
            if k.upper() not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR"}
        }
        self.env.setdefault("GIT_TERMINAL_PROMPT", "0")
        self.env.setdefault("GCM_INTERACTIVE", "never")
        self.env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
        self.env.setdefault("NO_COLOR", "1")

    def run(self, cwd: Path, *args: str, limit: int = 256 * 1024, git_prefix: bool = True) -> tuple[int, str]:
        argv = ([self.executable, "--no-pager", "--literal-pathspecs", *args]
                if git_prefix else [self.executable, *args])
        env = dict(self.env)
        # Preserve a repository/user-configured core.sshCommand instead of overriding it
        # with our default BatchMode wrapper (Git gives GIT_SSH_COMMAND higher precedence).
        # Skip this probe for strictly local Git subcommands that never invoke SSH.
        needs_ssh = bool(args) and args[0] in _NETWORK_GIT_COMMANDS
        if git_prefix and needs_ssh and "GIT_SSH_COMMAND" not in os.environ and env.get("GIT_SSH_COMMAND") == "ssh -o BatchMode=yes":
            try:
                probe = subprocess.run(
                    [self.executable, "--no-pager", "config", "--get", "core.sshCommand"],
                    cwd=cwd,
                    env={k: v for k, v in env.items() if k != "GIT_SSH_COMMAND"},
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if probe.returncode == 0 and probe.stdout.strip():
                    env.pop("GIT_SSH_COMMAND", None)
            except (OSError, subprocess.SubprocessError):
                pass
        job = _WindowsJob() if os.name == "nt" else None
        try:
            with subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=job is None,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process:
                if job is not None:
                    try:
                        job.assign(process.pid)
                    except OSError:
                        job.close()
                        job = None

                def _terminate() -> None:
                    try:
                        if job is not None and job.assigned:
                            job.terminate()
                        elif sys.platform != "win32":
                            os.killpg(process.pid, signal.SIGKILL)
                        elif process.poll() is None:
                            process.kill()
                    except OSError:
                        pass

                deadline = monotonic() + self.timeout
                timer = Timer(self.timeout, _terminate)
                timer.start()
                try:
                    assert process.stdout is not None
                    raw = process.stdout.read(limit + 1)
                    if len(raw) > limit:
                        _terminate()
                        raw = raw[:limit]
                    code = process.wait()
                    if monotonic() >= deadline:
                        raise DbtError("Git command timed out. Retry or use the interactive terminal handoff.")
                    return code, _sanitize_cli_output(raw)
                finally:
                    timer.cancel()
        except DbtError:
            raise
        except (OSError, ValueError) as exc:
            raise DbtError("Could not run Git or the host CLI for the active repository.") from exc
        finally:
            if job is not None:
                job.close()


def _displayable(text: str) -> bool:
    # Spaces and script/emoji joiners are authored text, not terminal or bidi controls.
    return all(c.isprintable() or c in "\r\n\t\u200c\u200d" or unicodedata.category(c) == "Zs" for c in text)


class _Git:
    def __init__(self, executable: str) -> None:
        self.args = [executable, "--no-pager", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null",
                     "-c", "core.fsmonitor=false", "-c", "submodule.recurse=false",
                     "-c", "core.untrackedCache=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false"]
        self._drivers: set[str] = set()
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1",
                        GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL="")

    def run(self, cwd: Path, *args: str, limit: int = 65536) -> tuple[int, bytes]:
        job = _WindowsJob() if os.name == "nt" else None
        try:
            with subprocess.Popen([*self.args, *args], cwd=cwd, env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  start_new_session=job is None,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
                if job is not None:
                    try:
                        job.assign(process.pid)
                    except OSError:
                        job.close()
                        job = None

                def _terminate() -> None:
                    try:
                        if job is not None and job.assigned:
                            job.terminate()
                        elif sys.platform != "win32":
                            os.killpg(process.pid, signal.SIGKILL)
                        elif process.poll() is None:
                            process.kill()
                    except OSError:
                        pass

                deadline = monotonic() + 5
                timer = Timer(5, _terminate)
                timer.start()
                try:
                    assert process.stdout is not None
                    output = process.stdout.read(limit + 1)
                    if len(output) > limit:
                        _terminate()
                        raise DbtError("Git output exceeds the display limit; no partial result is shown.")
                    code = process.wait()
                    if monotonic() >= deadline:
                        raise DbtError("Git timed out while reading or updating this repository.")
                    return code, output
                finally:
                    timer.cancel()
        except DbtError:
            raise
        except (OSError, ValueError) as exc:
            raise DbtError("Could not run Git for the active project.") from exc
        finally:
            if job is not None:
                job.close()

    def blob(self, directory: Path, revision: str, limit: int) -> str | None:
        code, size = self.run(directory, "cat-file", "-s", revision)
        if code:
            return None
        if int(size) > limit:
            raise DbtError("Git baseline exceeds the 2 MiB editor limit." if limit == _FILE_LIMIT else
                           "This file exceeds the Git preview limit.")
        code, data = self.run(directory, "cat-file", "blob", revision, limit=limit)
        if code:
            return None
        try:
            return data.decode("utf-8-sig")
        except UnicodeError as exc:
            raise DbtError("The Git baseline is not UTF-8 text.") from exc

    def blobs_batch(self, directory: Path, revisions: Sequence[str], limit: int) -> dict[str, str | None]:
        """Read multiple blob objects in a single git cat-file --batch subprocess."""
        unique = list(dict.fromkeys(r for r in revisions if r))
        if not unique:
            return {}
        if len(unique) == 1:
            return {unique[0]: self.blob(directory, unique[0], limit)}
        payload = ("\n".join(unique) + "\n").encode("utf-8")
        job = _WindowsJob() if os.name == "nt" else None
        results: dict[str, str | None] = {}
        try:
            with subprocess.Popen(
                [*self.args, "cat-file", "--batch"],
                cwd=directory,
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=job is None,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process:
                if job is not None:
                    try:
                        job.assign(process.pid)
                    except OSError:
                        job.close()
                        job = None

                def _terminate() -> None:
                    try:
                        if job is not None and job.assigned:
                            job.terminate()
                        elif sys.platform != "win32":
                            os.killpg(process.pid, signal.SIGKILL)
                        elif process.poll() is None:
                            process.kill()
                    except OSError:
                        pass

                deadline = monotonic() + 5
                timer = Timer(5, _terminate)
                timer.start()
                try:
                    assert process.stdin is not None and process.stdout is not None
                    process.stdin.write(payload)
                    process.stdin.close()
                    for rev in unique:
                        header = process.stdout.readline()
                        if not header:
                            results[rev] = None
                            continue
                        parts = header.rstrip(b"\r\n").split(b" ")
                        if len(parts) >= 2 and parts[-1] == b"missing":
                            results[rev] = None
                            continue
                        if len(parts) != 3 or parts[1] != b"blob":
                            results[rev] = None
                            continue
                        size = int(parts[2])
                        if size > limit:
                            _terminate()
                            raise DbtError("Git baseline exceeds the 2 MiB editor limit." if limit == _FILE_LIMIT else
                                           "This file exceeds the Git preview limit.")
                        data = process.stdout.read(size)
                        process.stdout.read(1)  # trailing LF
                        if len(data) != size:
                            results[rev] = None
                            continue
                        try:
                            results[rev] = data.decode("utf-8-sig")
                        except UnicodeError as exc:
                            _terminate()
                            raise DbtError("The Git baseline is not UTF-8 text.") from exc
                    process.wait()
                    if monotonic() >= deadline:
                        raise DbtError("Git timed out while reading or updating this repository.")
                finally:
                    timer.cancel()
        except DbtError:
            raise
        except (OSError, ValueError) as exc:
            raise DbtError("Could not run Git for the active project.") from exc
        finally:
            if job is not None:
                job.close()
        return results

    def disable_filters(self, root: Path) -> None:
        # Even ordinary status can call a repository-defined clean/process filter.
        # A required driver with no command fails closed if a file actually needs it.
        code, data = self.run(root, "config", "--null", "--name-only", "--get-regexp",
                              r"^filter\..*\.(clean|smudge|process)$")
        if code not in (0, 1):
            raise DbtError("Could not safely inspect this repository's Git configuration.")
        for driver in sorted({os.fsdecode(key.rsplit(b".", 1)[0]) for key in data.split(b"\0") if key}):
            if driver in self._drivers:
                continue
            self._drivers.add(driver)
            if "=" in driver or not driver.isprintable():
                raise DbtError("This repository configures an unsupported Git filter.")
            for suffix in ("clean=", "smudge=", "process=", "required=true"):
                self.args.extend(("-c", driver + "." + suffix))

    def prepare_status(self, root: Path) -> None:
        # Git delegates dirty checks to each populated gitlink. Discover those from the
        # index (not just .gitmodules, which can be missing) and disable their drivers too.
        root_key = str(root)
        cache_stamp = _repo_status_cache_key(root)
        if cache_stamp is not None:
            cached = _PREPARE_STATUS_CACHE.get(root_key)
            if cached is not None and cached[0] == cache_stamp:
                for driver in cached[1]:
                    if driver not in self._drivers:
                        self._drivers.add(driver)
                        for suffix in ("clean=", "smudge=", "process=", "required=true"):
                            self.args.extend(("-c", driver + "." + suffix))
                return
        pending = [root]
        visited: set[Path] = set()
        has_gitlinks = False
        deadline = monotonic() + 5
        while pending:
            directory = pending.pop()
            if directory in visited:
                continue
            visited.add(directory)
            if len(visited) > 64 or monotonic() >= deadline:
                raise DbtError("Git could not safely inspect all submodules within the status limit.")
            self.disable_filters(directory)
            code, index = self.run(directory, "ls-files", "--stage", "-z", limit=8 * 1024 * 1024)
            if code:
                raise DbtError("Git could not read the index; its status is unknown.")
            if not (index.startswith(b"160000 ") or b"\x00160000 " in index):
                continue
            has_gitlinks = True
            for entry in index.split(b"\0"):
                if not entry.startswith(b"160000 "):
                    continue
                _, _, raw = entry.partition(b"\t")
                try:
                    child = directory / _relative(os.fsdecode(raw))
                    if os.path.lexists(child / ".git"):
                        pending.append(_safe_root(child))
                except (DbtError, OSError, ValueError) as exc:
                    raise DbtError("Git could not safely inspect a submodule path.") from exc
        if cache_stamp is not None and not has_gitlinks:
            if len(_PREPARE_STATUS_CACHE) >= _PREPARE_STATUS_CACHE_LIMIT:
                _PREPARE_STATUS_CACHE.pop(next(iter(_PREPARE_STATUS_CACHE)))
            _PREPARE_STATUS_CACHE[root_key] = (cache_stamp, tuple(sorted(self._drivers)))


def _repository(home: str | Path) -> tuple[_Git, Path, Path] | None:
    if not home or not str(home).strip():
        return None
    try:
        directory = _safe_root(home)
    except (DbtError, OSError, ValueError):
        return None
    executable = shutil.which("git")
    if executable is None:
        return None
    git = _Git(executable)
    code, raw = git.run(directory, "rev-parse", "--show-toplevel")
    if code:
        if any((p / ".git").exists() for p in (directory, *directory.parents)):
            inside, value = git.run(directory, "rev-parse", "--is-inside-work-tree")
            if inside or value.strip() != b"false":
                raise DbtError("Git could not open this worktree.")
        return None
    root = Path(os.fsdecode(raw.removesuffix(b"\n")))
    if not root.is_absolute() or not directory.is_relative_to(root):
        raise DbtError("Git returned a worktree outside the active project location.")
    return git, directory, root


def _worktree_id(root: Path) -> tuple[int, int, int]:
    marker = root / ".git"
    try:
        if _linked(marker):
            raise DbtError("Git metadata reached through a symlink or junction is unsupported.")
        entry = marker.stat()
    except OSError as exc:
        raise DbtError("Git could not identify this worktree.") from exc
    # Linked worktrees use a gitdir pointer file, whose contents can change in place.
    return entry.st_dev, entry.st_ino, entry.st_mtime_ns if stat.S_ISREG(entry.st_mode) else 0


def _resolve_git_dirs(root: Path) -> tuple[Path, Path] | None:
    """Resolve (git_dir, common_dir) locally without spawning git subprocesses."""
    marker = root / ".git"
    try:
        if _linked(marker):
            return None
        if marker.is_dir():
            return marker, marker
        if marker.is_file():
            raw = marker.read_text(encoding="utf-8", errors="replace").splitlines()
            if not raw or not raw[0].startswith("gitdir:"):
                return None
            target = Path(raw[0].partition(":")[2].strip())
            git_dir = target if target.is_absolute() else (root / target)
            git_dir = git_dir.resolve()
            if not git_dir.is_dir():
                return None
            common_dir = git_dir
            common_marker = git_dir / "commondir"
            if not _linked(common_marker) and common_marker.is_file():
                cm_raw = common_marker.read_text(encoding="utf-8", errors="replace").strip()
                if cm_raw:
                    cm_path = Path(cm_raw)
                    common_dir = (cm_path if cm_path.is_absolute() else (git_dir / cm_path)).resolve()
            return git_dir, common_dir
    except OSError:
        return None
    return None


_CFG_SECTION_RE = re.compile(r'^\s*\[([^\s\]]+)(?:\s+"((?:\\.|[^"\\])*)")?\]\s*(?:[#;].*)?$')
_CFG_KEYVAL_RE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=\s*(.*?)\s*(?:[#;].*)?$")


def _read_remotes_and_branch_remote(
    common_dir: Path, ref: str
) -> tuple[tuple[str, ...], str] | None:
    """Fast-path read of remotes & branch.<ref>.remote from .git/config; returns None to fall back to git."""
    cfg_path = common_dir / "config"
    try:
        if _linked(cfg_path) or not cfg_path.is_file() or cfg_path.stat().st_size > 262_144:
            return None
        text = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    remotes: list[str] = []
    seen_remotes: set[str] = set()
    branch_remote = ""
    cur_section = ""
    cur_sub = ""
    for line in text.splitlines():
        m = _CFG_SECTION_RE.match(line)
        if m:
            cur_section = m.group(1).lower()
            cur_sub = m.group(2) or ""
            if cur_section in {"include", "includeif"}:
                return None  # Let git evaluate includes faithfully.
            if cur_section == "remote" and cur_sub and cur_sub not in seen_remotes:
                seen_remotes.add(cur_sub)
                remotes.append(cur_sub)
            continue
        if cur_section == "branch" and ref and cur_sub == ref:
            km = _CFG_KEYVAL_RE.match(line)
            if km and km.group(1).lower() == "remote":
                branch_remote = km.group(2).strip().strip('"')
    return tuple(remotes), branch_remote


def _snapshot(git: _Git, directory: Path, root: Path) -> GitStatus:
    git.prepare_status(root)
    code, output = git.run(root, "status", "--porcelain=v2", "--branch", "-z",
                           "--find-renames", "--untracked-files=all", limit=_STATUS_LIMIT)
    if code:
        raise DbtError("Git could not read the working tree; its status is unknown.")
    changes = []
    oid = branch = upstream_bytes = ab_bytes = b""
    records = iter(output.split(b"\0"))
    try:
        for row in records:
            if row.startswith(b"# branch.oid "):
                oid = row[len(b"# branch.oid "):]
            elif row.startswith(b"# branch.head "):
                branch = row[len(b"# branch.head "):]
            elif row.startswith(b"# branch.upstream "):
                upstream_bytes = row[len(b"# branch.upstream "):]
            elif row.startswith(b"# branch.ab "):
                ab_bytes = row[len(b"# branch.ab "):]
            elif row.startswith(b"? "):
                changes.append(GitChange("??", os.fsdecode(row[2:])))
            elif row.startswith((b"1 ", b"2 ", b"u ")):
                splits = {b"1": 8, b"2": 9, b"u": 10}[row[:1]]
                fields = row.split(b" ", splits)
                moved = row.startswith(b"2 ")
                unmerged = row.startswith(b"u ")
                changes.append(GitChange(
                    fields[1].decode("ascii").replace(".", " "), os.fsdecode(fields[splits]),
                    original=os.fsdecode(next(records)) if moved else "",
                    submodule=fields[2].startswith(b"S"),
                    index_oid="" if unmerged else fields[7].decode("ascii"),
                    index_mode="" if unmerged else fields[4].decode("ascii"),
                    head_oid="" if unmerged else fields[6].decode("ascii"),
                    head_mode="" if unmerged else fields[3].decode("ascii"),
                    similarity=int(fields[8][1:]) if moved else 0,
                ))
            elif row and not row.startswith(b"# "):
                raise ValueError
            if len(changes) > 5000:
                raise DbtError("Git status exceeds the 5,000-file display limit; no partial result is shown.")
        if not oid or not branch or not output.endswith(b"\0"):
            raise ValueError
        head = oid.decode("ascii")
    except DbtError:
        raise
    except (IndexError, UnicodeError, ValueError, StopIteration) as exc:
        raise DbtError("Git returned an unreadable status; refresh the repository.") from exc
    ref = os.fsdecode(branch)
    if branch == b"(detached)":  # This spelling is also a legal branch name.
        code, _ = git.run(root, "symbolic-ref", "--quiet", "HEAD")
        if code == 1:
            ref = ""
        elif code:
            raise DbtError("Git could not identify the current branch.")
    display = "".join(c if c.isprintable() else ascii(c)[1:-1] for c in ref) if ref else f"detached @ {head[:12]}"
    upstream = os.fsdecode(upstream_bytes) if upstream_bytes else ""
    ahead: int | None = None
    behind: int | None = None
    if ab_bytes:
        parts = ab_bytes.decode("ascii", errors="ignore").split()
        if len(parts) == 2 and parts[0].startswith("+") and parts[1].startswith("-"):
            try:
                ahead = int(parts[0][1:])
                behind = int(parts[1][1:])
            except ValueError:
                ahead = behind = None

    git_dirs = _resolve_git_dirs(root)
    remotes: tuple[str, ...] = ()
    branch_cfg_remote = ""
    fast_cfg = _read_remotes_and_branch_remote(git_dirs[1], ref) if git_dirs is not None else None
    if fast_cfg is not None:
        remotes, branch_cfg_remote = fast_cfg
    else:
        remote_code, remote_raw = git.run(root, "remote")
        if remote_code == 0 and remote_raw:
            remotes = tuple(line.strip() for line in os.fsdecode(remote_raw).splitlines() if line.strip())
    remote = ""
    if upstream and "/" in upstream:
        candidate_remote = upstream.partition("/")[0]
        if candidate_remote in remotes:
            remote = candidate_remote
    if not remote and ref:
        if fast_cfg is not None:
            remote = branch_cfg_remote
        else:
            cfg_code, cfg_raw = git.run(root, "config", "--get", f"branch.{ref}.remote")
            if cfg_code == 0 and cfg_raw.strip():
                remote = os.fsdecode(cfg_raw.strip())
    if not remote and remotes:
        remote = "origin" if "origin" in remotes else remotes[0]

    fetch_freshness: float | None = None
    if git_dirs is not None:
        fh_path = git_dirs[0] / "FETCH_HEAD"
        try:
            if not _linked(fh_path) and fh_path.is_file():
                fetch_freshness = fh_path.stat().st_mtime
        except OSError:
            fetch_freshness = None
    else:
        fh_code, fh_raw = git.run(root, "rev-parse", "--git-path", "FETCH_HEAD")
        if fh_code == 0 and fh_raw.strip():
            fh_path = Path(os.fsdecode(fh_raw.strip()))
            if not fh_path.is_absolute():
                fh_path = root / fh_path
            try:
                if not _linked(fh_path) and fh_path.is_file():
                    fetch_freshness = fh_path.stat().st_mtime
            except OSError:
                fetch_freshness = None

    return GitStatus(
        root, display, tuple(changes), directory, head, ref, _worktree_id(root),
        upstream=upstream, remote=remote, remotes=remotes,
        ahead=ahead, behind=behind, fetch_freshness=fetch_freshness,
    )


def git_status(home: str | Path) -> GitStatus | None:
    repository = _repository(home)
    return _snapshot(*repository) if repository is not None else None


def _captured(home: str | Path, status: GitStatus) -> tuple[_Git, Path, Path]:
    repository = _repository(home)
    if (repository is None or repository[1:] != (status.home, status.root)
            or _worktree_id(status.root) != status.worktree_id):
        raise DbtError("The active Git project changed. Refresh before continuing.")
    return repository


def create_git_branch(home: str | Path, status: GitStatus, name: str) -> None:
    git, directory, root = _captured(home, status)
    if not name or name.startswith("-") or not name.isprintable() or name == "@" or "@{" in name:
        raise DbtError("Enter a valid new Git branch name.")
    code, checked = git.run(root, "check-ref-format", "--branch", name)
    if code or os.fsdecode(checked.removesuffix(b"\n")) != name:
        raise DbtError("Enter a valid new Git branch name.")
    current = _snapshot(git, directory, root)
    if (current.ref, current.head) != (status.ref, status.head):
        raise DbtError("The current Git branch or HEAD changed. Refresh before creating a branch.")
    if name == current.ref or git.run(root, "show-ref", "--verify", "--quiet", "refs/heads/" + name)[0] == 0:
        raise DbtError("A branch with that name already exists.")
    if git.run(root, "switch", "--no-track", "--no-recurse-submodules", "-c", name)[0]:
        raise DbtError("Git could not create and switch to the new branch. Check the name and repository state.")


def _preview_path(directory: Path, root: Path, path: str, project: _FilePublisher | None) -> bool:
    try:
        file = root / _relative(path)
        relative = file.relative_to(directory)
        if project is not None:
            project.editable_path(relative.as_posix())
            return True
        if file.name.casefold() in _EXCLUDED:
            return False
        return (file.name in _CONTROL_FILES or not file.name.startswith(".") and file.suffix.lower() in _EDITABLE) and not (
            any(part.startswith(".") or part.casefold() in {"target", "logs", "dbt_packages", "dbt_modules",
                                                            "node_modules", "__pycache__"} for part in relative.parts[:-1])
            or any(_linked(item) for item in (file, *file.parents)))
    except (DbtError, OSError, ValueError):
        return False


def git_change_diff(home: str | Path, status: GitStatus, change: GitChange) -> str:
    git, directory, root = _captured(home, status)
    if change not in status.changes:
        raise DbtError("This file is not in the captured Git status.")
    if change.xy == "??":
        return "Untracked file. Its contents have not been read."
    if change.submodule:
        return "Metadata only: this is a submodule. Its contents are not previewed."
    paths = (change.path, change.original) if change.original else (change.path,)
    try:
        project = open_project_files(directory) if os.path.lexists(directory / "dbt_project.yml") else None
    except DbtError:
        return "Preview unavailable: the project's file exclusions could not be read."
    if (project is not None and project.config_error) or not all(_preview_path(directory, root, p, project) for p in paths):
        return "Metadata only: this path is protected or outside the active project's editable files."
    if "U" in change.xy or change.xy in {"DD", "AA"}:
        return "Unmerged file. A two-way patch is unavailable."
    current = _snapshot(git, directory, root)
    if project is None:
        config = (directory / "dbt_project.yml").relative_to(root).as_posix()
        if any(config in (item.path, item.original) for item in current.changes):
            return "Preview unavailable: the project's file exclusions could not be read."
    if (current.ref, current.head) != (status.ref, status.head) or change not in current.changes:
        raise DbtError("Git HEAD or the selected file's status changed. Refresh before opening the diff.")
    limit = _PATCH_LIMIT // 4
    index_path = change.original if change.xy[1] in "RC" else change.path
    head_path = change.original if change.xy[0] in "RC" else index_path

    def baseline(revision: str) -> str:
        value = git.blob(root, revision, limit)
        if value is None:
            raise DbtError("Git could not read the captured file revision. Refresh the status.")
        return value

    # Address the captured blob, never a mutable index entry between size and content reads.
    index = baseline(change.index_oid) if change.xy[0] != "D" and change.xy[1] != "A" else ""
    patches = []
    if change.xy[0] != " ":
        head = baseline(status.head + ":" + head_path) if change.xy[0] != "A" else ""
        patches.append(("Staged", head, index, "HEAD/" + head_path, "index/" + index_path))
    if change.xy[1] != " ":
        disk = ""
        if change.xy[1] != "D":
            file = root / change.path
            try:
                entry = file.lstat()
                if not stat.S_ISREG(entry.st_mode):
                    return "Metadata only: this is not a regular file."
                with file.open("rb") as handle:
                    if (not os.path.samestat(entry, os.fstat(handle.fileno()))
                            or not _preview_path(directory, root, change.path, project)):
                        raise DbtError("The file changed while opening the preview. Refresh the status.")
                    data = handle.read(limit + 1)
                if len(data) > limit:
                    raise DbtError("This file exceeds the Git preview limit.")
                disk = data.decode("utf-8-sig")
            except (OSError, UnicodeError) as exc:
                raise DbtError("Could not read this file as UTF-8 text. Refresh the status.") from exc
        patches.append(("Working tree", index, disk, "index/" + index_path, "disk/" + change.path))
    sections = []
    for title, before, after, left, right in patches:
        if not (_displayable(before) and _displayable(after)):
            return "Metadata only: this file contains non-displayable text."
        if max(len(before.splitlines()), len(after.splitlines())) > 2000:
            raise DbtError("This file exceeds the Git preview line limit.")
        sections.append(title + "\n" + (file_diff(before, after, left, right) or "No text changes.\n"))
    return "\n\n".join(sections)


def file_diff(before: str, after: str, left: str, right: str) -> str:
    # difflib does not terminate the final hunk line if the file lacks a newline.
    lines = unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True), fromfile=left, tofile=right)
    return "".join(line if line.endswith(("\n", "\r")) else line + "\n\\ No newline at end of file\n" for line in lines)


def git_diff(project: _FilePublisher, relative: str, draft: str) -> str:
    disk = project.read(relative, missing=True)
    if not (_displayable(disk.text) and _displayable(draft)):
        raise DbtError("Git Diff requires displayable text.")
    git = shutil.which("git")
    command = _Git(git) if git is not None else None

    prefix = None
    if command is not None:
        code, output = command.run(project.root, "rev-parse", "--show-prefix")
        if code == 0:
            prefix = os.fsdecode(output.removesuffix(b"\n"))
    sections = []
    if command is not None and prefix is not None:
        path = prefix + relative
        head, staged = (command.blob(project.root, rev + path, _FILE_LIMIT) for rev in ("HEAD:", ":"))
        if not (_displayable(head or "") and _displayable(staged or "")):
            raise DbtError("The Git baseline contains non-displayable text.")
        if head is None and staged is None:
            sections.append("Untracked in Git: " + relative)
        for title, before, after, left, right in (
            ("Staged", head, staged, "HEAD", "index"),
            ("Working tree", staged, disk.text if disk.revision else None, "index", "disk"),
        ):
            if before != after:
                sections.append(title + "\n" + (file_diff(before or "", after or "", f"{left}/{relative}", f"{right}/{relative}")
                                                  or "Empty file added or removed.\n"))
    else:
        sections.append("Git is not installed." if git is None else "Project is not in a Git working tree.")
    diff = file_diff(disk.text, draft, f"disk/{relative}", f"draft/{relative}")
    if diff:
        sections.append("Editor draft (not saved)\n" + diff)
    return "\n\n".join(sections) or "No changes in Git or the editor."


def inline_git_baseline(home: str, relative: str) -> str | None:
    """Read one confined regular HEAD blob. None means this path is new to HEAD."""
    project = open_project_files(home, require_project=True)
    assert project is not None
    file = project.editable_path(relative)
    if project.config_error and relative != "dbt_project.yml":
        raise DbtError("Cannot verify the project's file exclusions.")
    if file.exists() and not file.is_file():
        raise DbtError("Not a regular project file.")
    repository = _repository(project.root)
    if repository is None:
        raise DbtError("Git is unavailable or the project is not in a Git working tree.")
    git, _, root = repository
    _worktree_id(root)
    path = file.relative_to(root).as_posix()
    code, entry = git.run(root, "ls-tree", "-z", "HEAD", "--", path)
    if code:
        # Only an unborn branch has an intentionally missing HEAD.
        code, ref = git.run(root, "symbolic-ref", "--quiet", "HEAD")
        if not code and git.run(root, "show-ref", "--verify", "--quiet", os.fsdecode(ref.rstrip(b"\n")))[0] == 1:
            return None
        raise DbtError("Git could not read the HEAD tree.")
    if not entry:
        return None
    info, _, name = entry.partition(b"\t")
    fields = info.split()
    if (len(fields) != 3 or fields[:2] not in ([b"100644", b"blob"], [b"100755", b"blob"])
            or name != os.fsencode(path) + b"\0"):
        raise DbtError("The HEAD entry is not a regular project file.")
    text = git.blob(root, fields[2].decode("ascii"), _PATCH_LIMIT)
    if text is None:
        raise DbtError("Git could not read the HEAD blob.")
    return text


@dataclass(frozen=True)
class InlineChanges:
    added: frozenset[int]
    removed: dict[int, tuple[str, ...]]  # Old lines immediately before this draft row (or EOF).


def inline_changes(before: str | None, draft: str) -> InlineChanges:
    """Compare physical lines, including their terminators; do not normalize the draft."""
    def lines(text: str) -> list[str]:
        if len(text) > _PATCH_LIMIT:
            raise DbtError("This file exceeds the 128 KiB inline diff limit.")
        if not _displayable(text):
            raise DbtError("This file contains non-displayable text.")
        if not text.isascii() and len(text.encode('utf-8')) > _PATCH_LIMIT:
            raise DbtError("This file exceeds the 128 KiB inline diff limit.")
        result = text.splitlines(keepends=True)
        if len(result) > 2000:
            raise DbtError("This file exceeds the 2,000-line inline diff limit.")
        return result

    old, new = lines(before or ''), lines(draft)
    added: set[int] = set()
    removed: dict[int, tuple[str, ...]] = {}
    for a, b, c, d in changed_ranges(old, new):
        added.update(range(c, d))
        if a < b:
            removed[c] = tuple(line.rstrip('\r\n') for line in old[a:b])
    return InlineChanges(frozenset(added), removed)


def _needs_interactive_hint(output: str) -> bool:
    low = output.lower()
    return any(token in low for token in (
        "terminal prompts disabled",
        "could not read username",
        "could not read password",
        "authentication failed",
        "permission denied (publickey)",
        "gpg failed to sign",
        "signing failed",
        "pinentry",
        "passphrase",
        "host key verification failed",
    ))


def _is_divergence_output(output: str) -> bool:
    low = output.lower()
    return any(token in low for token in (
        "not possible to fast-forward",
        "divergent branches",
        "need to specify how to reconcile",
        "cannot fast-forward",
        "non-fast-forward",
    ))


def _user_git(home: str | Path, status: GitStatus) -> tuple[_Git, _UserGit, Path, Path]:
    git, directory, root = _captured(home, status)
    return git, _UserGit(git.args[0]), directory, root


def list_git_branches(home: str | Path, status: GitStatus) -> tuple[GitBranch, ...]:
    """List local and remote tracking branches for the captured repository."""
    git, _, root = _captured(home, status)
    code, raw = git.run(
        root,
        "for-each-ref",
        "--format=%(HEAD)%00%(refname)%00%(refname:short)%00%(upstream:short)",
        "refs/heads",
        "refs/remotes",
        limit=512 * 1024,
    )
    if code:
        raise DbtError("Git could not list branches for this repository.")
    local_names: set[str] = set()
    locals_list: list[GitBranch] = []
    remotes_list: list[GitBranch] = []
    for line in raw.splitlines():
        parts = line.split(b"\x00")
        if len(parts) != 4:
            continue
        head_mark = parts[0] == b"*"
        full_ref = os.fsdecode(parts[1])
        short = os.fsdecode(parts[2])
        upstream = os.fsdecode(parts[3])
        if not short or short.endswith("/HEAD"):
            continue
        if full_ref.startswith("refs/heads/"):
            local_names.add(short)
            locals_list.append(GitBranch(short, current=head_mark, remote=False, upstream=upstream))
        elif full_ref.startswith("refs/remotes/"):
            remotes_list.append(GitBranch(short, current=False, remote=True))
    locals_list.sort(key=lambda item: (not item.current, item.name.casefold()))
    filtered_remotes = [
        item for item in sorted(remotes_list, key=lambda b: b.name.casefold())
        if item.name.partition("/")[2] not in local_names
    ]
    return tuple((*locals_list, *filtered_remotes))


def switch_git_branch(home: str | Path, status: GitStatus, branch: str, *, track_remote: bool = False) -> GitOpResult:
    """Switch to an existing local branch (or create a tracking branch from a remote ref)."""
    git, user_git, directory, root = _user_git(home, status)
    name = branch.strip()
    if not name or name.startswith("-") or not name.isprintable() or "\n" in name or "\r" in name:
        raise DbtError("Select a valid Git branch name.")
    current = _snapshot(git, directory, root)
    if (current.ref, current.head) != (status.ref, status.head):
        raise DbtError("The current Git branch or HEAD changed. Refresh before switching branches.")
    if not track_remote and name == current.ref:
        return GitOpResult(True, f"Already on {name}.")
    args = ("switch", "--no-recurse-submodules", "--track", name) if track_remote else (
        "switch", "--no-recurse-submodules", name,
    )
    code, out = user_git.run(root, *args)
    if code:
        detail = out.splitlines()[0] if out else "Check for uncommitted changes or conflicts."
        return GitOpResult(False, f"Could not switch to {name}: {detail}", output=out,
                           needs_interactive=_needs_interactive_hint(out))
    return GitOpResult(True, f"Switched to {name}.", output=out)


def git_fetch(home: str | Path, status: GitStatus, *, remote: str = "") -> GitOpResult:
    """Fetch remote refs using real Git auth and update ahead/behind + FETCH_HEAD freshness."""
    _, user_git, _, root = _user_git(home, status)
    target_remote = remote.strip() or status.remote
    if target_remote:
        if target_remote.startswith("-") or not target_remote.isprintable():
            raise DbtError("Invalid Git remote name.")
        code, out = user_git.run(root, "fetch", "--prune", target_remote)
        label = target_remote
    elif status.remotes:
        code, out = user_git.run(root, "fetch", "--all", "--prune")
        label = "all remotes"
    else:
        raise DbtError("No Git remote is configured for this repository.")
    if code:
        detail = out.splitlines()[0] if out else "Check network access and Git credentials."
        return GitOpResult(False, f"Git fetch failed ({label}): {detail}", output=out,
                           needs_interactive=_needs_interactive_hint(out))
    return GitOpResult(True, f"Fetched {label}.", output=out)


def git_pull_ff_only(home: str | Path, status: GitStatus) -> GitOpResult:
    """Pull from upstream strictly with --ff-only, halting cleanly on divergence."""
    git, user_git, directory, root = _user_git(home, status)
    current = _snapshot(git, directory, root)
    if (current.ref, current.head) != (status.ref, status.head):
        raise DbtError("The current Git branch or HEAD changed. Refresh before pulling.")
    if not current.ref:
        raise DbtError("Cannot pull while HEAD is detached. Switch to a branch first.")
    if not current.upstream:
        raise DbtError(f"Branch {current.ref!r} has no upstream tracking branch configured.")
    if current.upstream != status.upstream:
        raise DbtError("The upstream branch changed. Refresh before pulling.")
    code, out = user_git.run(root, "pull", "--ff-only", "--no-recurse-submodules")
    if code:
        low_out = out.lower()
        if any(tok in low_out for tok in (
            "local changes", "overwritten by merge", "untracked working tree files", "unstaged changes",
        )):
            return GitOpResult(
                False,
                "Pull (--ff-only) halted: uncommitted local changes would be overwritten. "
                "Commit, stage, or stash your local modifications before pulling.",
                output=out,
                diverged=False,
                needs_interactive=True,
            )
        if _is_divergence_output(out):
            ahead_n = current.ahead or 0
            behind_n = current.behind or 0
            if ahead_n > 0:
                detail_counts = f"{ahead_n} local unpushed commit{'s' if ahead_n != 1 else ''} ahead, {behind_n} behind"
            else:
                detail_counts = "local unpushed commits vs upstream history"
            return GitOpResult(
                False,
                f"Branch has diverged from upstream ({detail_counts}); pull halted safely (--ff-only). "
                "Use interactive terminal recovery to rebase or merge.",
                output=out,
                diverged=True,
                needs_interactive=True,
            )
        detail = out.splitlines()[0] if out else "Check upstream state, conflicts, or credentials."
        return GitOpResult(False, f"Git pull (--ff-only) failed: {detail}", output=out,
                           needs_interactive=_needs_interactive_hint(out))
    return GitOpResult(True, "Fast-forwarded from upstream." if "Already up to date" not in out else "Already up to date.",
                       output=out)


def project_stage_paths(status: GitStatus, drafts: tuple[str, ...] = ()) -> list[str]:
    """Exact non-private project files, never directory pathspecs or other projects."""
    directory = status.home or status.root
    project = open_project_files(directory) if os.path.lexists(directory / "dbt_project.yml") else None
    if project is not None and project.config_error:
        raise DbtError("Fix dbt_project.yml before adding all files; project exclusions are unknown.")
    excluded = set(drafts)
    paths = []
    for change in status.changes:
        if not change.unstaged or not status.project_file(change):
            continue
        relative = status.project_path(change.path)
        if relative in excluded:
            continue
        file = directory / relative
        if project is not None and not project._visible(file):
            continue
        if any(_linked(part) for part in (file, *file.parents)) or file.is_dir():
            continue
        if file.is_file() or change.xy[1] == "D":
            paths.append(change.path)
    return paths


@contextmanager
def git_pathspec_file(paths: list[str]) -> Iterator[str]:
    """A single literal Git operation even for lists longer than the OS command line."""
    with tempfile.NamedTemporaryFile(delete_on_close=False) as handle:
        for path in paths:
            handle.write(os.fsencode(path) + b"\0")
        handle.close()
        yield f"--pathspec-from-file={handle.name}"


def _change_index(home: str | Path, status: GitStatus, path: str | None, *, stage: bool,
                  drafts: tuple[str, ...] = (), project_only: bool = False) -> GitOpResult:
    git, user_git, directory, root = _user_git(home, status)
    current = _snapshot(git, directory, root)
    if (current.ref, current.head) != (status.ref, status.head):
        raise DbtError("The branch changed. Refresh before changing the staged files.")
    if path is not None:
        selected = next((c for c in status.changes if c.path == path), None)
        if not selected or selected not in current.changes:
            raise DbtError("The selected file changed. Refresh and select it again.")
        if selected.conflict or not (selected.unstaged if stage else selected.staged):
            raise DbtError("No eligible changes for this file. Resolve any conflicts first.")
        if project_only and not status.project_file(selected):
            raise DbtError("This file is outside the project or protected.")
        paths = [_relative(path).as_posix()]
        if stage and ((root / paths[0]).is_dir() or _linked(root / paths[0])):
            raise DbtError("Select a regular file, not a directory, link or submodule.")
        if not stage and selected.xy[0] == "R" and selected.original:
            paths.append(_relative(selected.original).as_posix())
    else:
        if current.changes != status.changes:
            raise DbtError("The file list changed. Refresh and review it again.")
        if any(change.conflict for change in status.changes):
            raise DbtError("Resolve merge conflicts before changing all staged files.")
        if stage:
            paths = project_stage_paths(current, drafts)
        else:
            paths = []
            for change in current.changes:
                if change.staged and (not project_only or current.project_file(change)):
                    paths.append(change.path)
                    if change.xy[0] == "R" and change.original:
                        paths.append(change.original)
    if not paths:
        return GitOpResult(False, "No eligible files. Unsaved, protected and outside-project files are skipped.")
    args = ("add", "-A") if stage else (
        ("rm", "--cached") if current.head == "(initial)" else ("restore", "--staged")
    )
    if len(paths) == 1:
        code, out = user_git.run(root, *args, "--", paths[0])
    else:
        with git_pathspec_file(paths) as spec:
            code, out = user_git.run(root, *args, spec, "--pathspec-file-nul")
    if code:
        detail = out.splitlines()[0] if out else "Could not update the Git index."
        return GitOpResult(False, f"Git could not {'stage' if stage else 'unstage'} files: {detail}", output=out)
    label = path or ("project changes" if stage or project_only else "all changes")
    return GitOpResult(True, f"{'Staged' if stage else 'Unstaged'} {label}.", output=out)


def git_stage_path(home: str | Path, status: GitStatus, path: str, *, project_only: bool = False) -> GitOpResult:
    return _change_index(home, status, path, stage=True, project_only=project_only)


def git_stage_all(home: str | Path, status: GitStatus, *, drafts: tuple[str, ...] = ()) -> GitOpResult:
    return _change_index(home, status, None, stage=True, drafts=drafts, project_only=True)


def git_unstage_path(home: str | Path, status: GitStatus, path: str) -> GitOpResult:
    return _change_index(home, status, path, stage=False)


def git_unstage_all(home: str | Path, status: GitStatus, *, project_only: bool = False) -> GitOpResult:
    return _change_index(home, status, None, stage=False, project_only=project_only)


def git_discard_path(home: str | Path, status: GitStatus, path: str, *, xy: str = "") -> GitOpResult:
    """Discard working-tree edits for one tracked file (never deletes untracked files or unmerged paths)."""
    git, user_git, directory, root = _user_git(home, status)
    clean = _relative(path).as_posix()
    current = _snapshot(git, directory, root)
    if (current.ref, current.head) != (status.ref, status.head):
        raise DbtError("Git branch or HEAD changed. Refresh before discarding changes.")
    live_change = next((c for c in current.changes if c.path == clean), None)
    eff_xy = live_change.xy if live_change is not None else xy
    if eff_xy == "??":
        return GitOpResult(
            False,
            f"{clean} is untracked; Discard never deletes untracked files. Delete it explicitly if unwanted.",
        )
    if "U" in eff_xy or eff_xy in {"DD", "AA"}:
        return GitOpResult(False, f"{clean} has merge conflicts. Resolve conflicts before discarding.")
    if live_change is None or (len(eff_xy) == 2 and eff_xy[1] == " "):
        return GitOpResult(
            False,
            f"{clean} has no unstaged working-tree edits to discard (use Unstage for staged changes).",
        )
    code, out = user_git.run(root, "restore", "--worktree", "--", clean)
    if code:
        detail = out.splitlines()[0] if out else "Could not restore working-tree file."
        return GitOpResult(False, f"Failed to discard {clean}: {detail}", output=out)
    return GitOpResult(True, f"Discarded working-tree changes to {clean}.", output=out)


def _patch_path(path: str) -> str:
    # A filename must never inject a second patch line or terminal controls.
    return path if path.isprintable() and '"' not in path and "\\" not in path else json.dumps(path)


def _staged_file_diff(git: _Git, root: Path, item: GitChange, *,
                      blobs: Mapping[str, str | None] | None = None) -> str:
    """Format the captured blobs, without asking Git to diff a live index or run diff drivers."""
    kind = item.xy[0]
    new = item.original if item.xy[1] in "RC" else item.path
    old = item.original if kind in "RC" else new
    left, right = _patch_path("a/" + old), _patch_path("b/" + new)
    header = [f"diff --git {left} {right}"]
    if kind == "A":
        header.append(f"new file mode {item.index_mode}")
        left = "/dev/null"
    elif kind == "D":
        header.append(f"deleted file mode {item.head_mode}")
        right = "/dev/null"
    elif item.head_mode != item.index_mode:
        header.extend((f"old mode {item.head_mode}", f"new mode {item.index_mode}"))
    if kind in "RC":
        action = "rename" if kind == "R" else "copy"
        header.extend((f"similarity index {item.similarity}%", f"{action} from {_patch_path(old)}",
                       f"{action} to {_patch_path(new)}"))
    if item.head_oid == item.index_oid:
        return "\n".join(header) + "\n"

    limit = _PATCH_LIMIT // 4
    before = "" if kind == "A" else (blobs.get(item.head_oid) if blobs is not None else git.blob(root, item.head_oid, limit))
    after = "" if kind == "D" else (blobs.get(item.index_oid) if blobs is not None else git.blob(root, item.index_oid, limit))
    if before is None or after is None:
        raise DbtError("Git could not read the captured file revision. Refresh the status.")
    if not (_displayable(before) and _displayable(after)):
        header.append("Metadata only: non-displayable text.\n")
    elif max(len(before.splitlines()), len(after.splitlines())) > 2000:
        header.append("Exceeds the Git preview line limit.\n")
    else:
        mode = f" {item.index_mode}" if item.head_mode == item.index_mode else ""
        header.append(f"index {item.head_oid[:7]}..{item.index_oid[:7]}{mode}")
        header.append(file_diff(before, after, left, right))
    return "\n".join(header)


def git_staged_diff(home: str | Path, status: GitStatus, path: str | None = None) -> str:
    """Preview staged changes safely, respecting project exclusions and display bounds."""
    git, directory, root = _captured(home, status)
    current = _snapshot(git, directory, root)
    if (current.ref, current.head) != (status.ref, status.head):
        raise DbtError("Git HEAD changed. Refresh before inspecting staged diffs.")
    staged = [
        item for item in current.changes
        if item.xy != "??" and item.xy[0] != " " and (path is None or item.path == path)
    ]
    if not staged:
        return "No staged changes."
    try:
        project = open_project_files(directory) if os.path.lexists(directory / "dbt_project.yml") else None
    except DbtError:
        project = None
    classified: list[tuple[GitChange, str | None]] = []
    oids_needed: list[str] = []
    for item in staged:
        paths = (item.path, item.original) if item.original else (item.path,)
        if item.submodule:
            note = "Metadata only: submodule."
        elif (project is not None and project.config_error) or not all(_preview_path(directory, root, p, project) for p in paths):
            note = "Metadata only: path is protected or outside editable project files."
        elif item.conflict:
            note = "Unmerged file."
        else:
            note = None
            if item.head_oid != item.index_oid:
                kind = item.xy[0]
                if kind != "A":
                    oids_needed.append(item.head_oid)
                if kind != "D":
                    oids_needed.append(item.index_oid)
        classified.append((item, note))
    blobs = git.blobs_batch(root, oids_needed, _PATCH_LIMIT // 4) if oids_needed else {}
    sections: list[str] = []
    for item, note in classified:
        if note is None:
            sections.append(_staged_file_diff(git, root, item, blobs=blobs))
        else:
            sections.append(f"Staged · {_patch_path(item.path)}\n{note}\n")
    return "".join(sections)


def git_commit(home: str | Path, status: GitStatus, message: str) -> GitOpResult:
    """Commit staged changes preserving real Git hooks, auth, and commit signing."""
    git, user_git, directory, root = _user_git(home, status)
    text = message.strip()
    if not text:
        raise DbtError("Enter a commit message.")
    current = _snapshot(git, directory, root)
    if (current.ref, current.head) != (status.ref, status.head):
        raise DbtError("Git branch or HEAD changed. Refresh before committing.")
    if any(item.conflict for item in current.changes):
        raise DbtError("Resolve merge conflicts before committing.")
    staged = tuple(item for item in current.changes if item.staged)
    if not staged:
        raise DbtError("Stage at least one file before committing.")
    if staged != tuple(item for item in status.changes if item.staged):
        raise DbtError("Staged files changed. Review the updated selection before committing.")
    code, out = user_git.run(root, "commit", "-m", text)
    if code:
        detail = out.splitlines()[0] if out else "Check Git hooks, author identity, or signing setup."
        return GitOpResult(False, f"Git commit failed: {detail}", output=out,
                           needs_interactive=_needs_interactive_hint(out))
    summary = out.splitlines()[0] if out else "Commit created."
    return GitOpResult(True, summary, output=out)


def git_push(home: str | Path, status: GitStatus, *, remote: str = "", set_upstream: bool = False) -> GitOpResult:
    """Push the current branch, or publish it with -u when no upstream exists."""
    git, user_git, directory, root = _user_git(home, status)
    current = _snapshot(git, directory, root)
    if (current.ref, current.head) != (status.ref, status.head):
        raise DbtError("Git branch or HEAD changed. Refresh before pushing.")
    if not current.ref:
        raise DbtError("Cannot push a detached HEAD. Switch to or create a branch first.")
    if (current.upstream, current.remote, current.remotes) != (status.upstream, status.remote, status.remotes):
        raise DbtError("The push destination changed. Refresh and review the remote again.")
    publish = set_upstream or not current.upstream
    if publish:
        target_remote = remote.strip() or current.remote or (current.remotes[0] if current.remotes else "")
        if not target_remote:
            raise DbtError("No Git remote is configured for this repository.")
        if target_remote.startswith("-") or not target_remote.isprintable():
            raise DbtError("Invalid Git remote name.")
        code, out = user_git.run(root, "push", "-u", target_remote, current.ref)
        action = f"Published {current.ref} to {target_remote}"
    else:
        code, out = user_git.run(root, "push")
        action = f"Pushed {current.ref} to {current.upstream}"
    if code:
        detail = out.splitlines()[0] if out else "Check remote permissions, hooks, or push rejection."
        return GitOpResult(False, f"Git push failed: {detail}", output=out,
                           diverged=_is_divergence_output(out) or "rejected" in out.lower(),
                           needs_interactive=_needs_interactive_hint(out))
    return GitOpResult(True, f"{action}.", output=out)


def git_remote_urls(home: str | Path, status: GitStatus) -> dict[str, str]:
    """Return credential-sanitized URLs for all remotes in the captured repository."""
    git, _, root = _captured(home, status)
    urls: dict[str, str] = {}
    for remote in status.remotes:
        if not remote or remote.startswith("-"):
            continue
        code, raw = git.run(root, "remote", "get-url", remote)
        if code == 0 and raw.strip():
            urls[remote] = _sanitize_remote_url(os.fsdecode(raw.strip()))
    return urls


def detect_pr_host_cli(home: str | Path, status: GitStatus) -> PrHostCli | None:
    """Detect an installed host CLI (gh or glab) matching the repository remote or enterprise host env."""
    git, _, root = _captured(home, status)
    remotes_to_check = [r for r in (status.remote, "upstream", "origin", *status.remotes) if r]
    remote_url = ""
    for candidate in dict.fromkeys(remotes_to_check):
        code, raw = git.run(root, "remote", "get-url", candidate)
        if code == 0 and raw.strip():
            url = _sanitize_remote_url(os.fsdecode(raw.strip()))
            if not remote_url:
                remote_url = url
            if "github" in url.lower() or "gitlab" in url.lower():
                remote_url = url
                break
    gh = shutil.which("gh")
    glab = shutil.which("glab")
    low = remote_url.lower()
    if os.environ.get("GH_HOST") and gh:
        return PrHostCli("gh", gh, remote_url)
    if os.environ.get("GITLAB_HOST") and glab:
        return PrHostCli("glab", glab, remote_url)
    if "gitlab" in low:
        if glab:
            return PrHostCli("glab", glab, remote_url)
        if gh:
            return PrHostCli("gh", gh, remote_url)
        return None
    if "github" in low:
        if gh:
            return PrHostCli("gh", gh, remote_url)
        if glab:
            return PrHostCli("glab", glab, remote_url)
        return None
    if gh:
        return PrHostCli("gh", gh, remote_url)
    if glab:
        return PrHostCli("glab", glab, remote_url)
    return None


def create_pull_request(
    home: str | Path,
    status: GitStatus,
    *,
    title: str,
    body: str = "",
    base: str = "",
    draft: bool = False,
) -> PrResult:
    """Create a pull/merge request via the installed host CLI (gh or glab)."""
    git, directory, root = _captured(home, status)
    current = _snapshot(git, directory, root)
    if (current.ref, current.head) != (status.ref, status.head):
        raise DbtError("Git branch or HEAD changed. Refresh before creating a pull request.")
    if not current.ref:
        raise DbtError("Switch to a branch before creating a pull request.")
    clean_title = title.strip()
    if not clean_title:
        raise DbtError("Enter a pull request title.")
    host = detect_pr_host_cli(home, current)
    if host is None:
        raise DbtError("Neither GitHub CLI (gh) nor GitLab CLI (glab) was found on PATH.")
    runner = _UserGit(host.executable, timeout=60.0)
    if host.kind == "gh":
        args = ["pr", "create", "--title", clean_title, "--body", body]
        if base.strip():
            args.extend(["--base", base.strip()])
        if draft:
            args.append("--draft")
    else:
        args = ["mr", "create", "--title", clean_title, "--description", body, "--yes"]
        if base.strip():
            args.extend(["--target-branch", base.strip()])
        if draft:
            args.append("--draft")
    code, out = runner.run(root, *args, git_prefix=False)
    if code:
        if "already exists" in out.lower():
            existing_url = ""
            url_hit = re.search(r"https?://\S+", out)
            if url_hit:
                existing_url = url_hit.group(0)
            if not existing_url:
                try:
                    view_args = (
                        ("pr", "view", "--json", "url")
                        if host.kind == "gh"
                        else ("mr", "view", "-F", "json")
                    )
                    v_code, v_out = runner.run(root, *view_args, git_prefix=False)
                    if v_code == 0 and v_out:
                        v_data = json.loads(v_out)
                        existing_url = str(v_data.get("url") or v_data.get("web_url") or "")
                except (DbtError, ValueError):
                    pass
            msg = (
                f"Existing PR already open for {status.ref}: {existing_url}"
                if existing_url
                else f"A PR/MR already exists for branch {status.ref}."
            )
            return PrResult(host.kind, existing_url, msg, output=out, already_exists=True)
        detail = out.splitlines()[0] if out else f"{host.kind} exited with code {code}."
        raise DbtError(f"Could not create PR via {host.kind}: {detail}")
    url_match = re.search(r"https?://\S+", out)
    url = url_match.group(0) if url_match else ""
    msg = f"Created PR via {host.kind}: {url}" if url else f"Created PR via {host.kind}."
    return PrResult(host.kind, url, msg, output=out)


def pr_check_status(home: str | Path, status: GitStatus) -> PrStatusReport:
    """Read PR metadata and check rollup for the current branch via gh or glab."""
    _, _, root = _captured(home, status)
    if not status.ref:
        raise DbtError("Switch to a branch to inspect pull request checks.")
    host = detect_pr_host_cli(home, status)
    if host is None:
        raise DbtError("Neither GitHub CLI (gh) nor GitLab CLI (glab) was found on PATH.")
    runner = _UserGit(host.executable, timeout=45.0)
    if host.kind == "gh":
        code, out = runner.run(
            root,
            "pr", "view",
            "--json", "number,title,url,state,isDraft,mergeStateStatus,statusCheckRollup",
            git_prefix=False,
        )
        if code:
            detail = out.splitlines()[0] if out else "No pull request found for this branch."
            raise DbtError(f"gh pr view failed: {detail}")
        try:
            payload = json.loads(out)
        except ValueError as exc:
            raise DbtError("gh returned unreadable PR JSON output.") from exc
        checks: list[PrCheck] = []
        for entry in payload.get("statusCheckRollup") or ():
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("context") or "check")
            st = str(entry.get("status") or entry.get("state") or "").upper()
            conc = str(entry.get("conclusion") or "").upper()
            url = str(entry.get("detailsUrl") or entry.get("targetUrl") or "")
            checks.append(PrCheck(name=name, status=st, conclusion=conc, url=url))
        number = str(payload.get("number") or "")
        title = str(payload.get("title") or "")
        url = str(payload.get("url") or "")
        state = str(payload.get("state") or "")
        draft = bool(payload.get("isDraft", False))
        merge_state = str(payload.get("mergeStateStatus") or "")
        summary = _format_pr_summary(host.kind, number, title, state, draft, merge_state, checks)
        return PrStatusReport(host.kind, number, title, url, state, draft, merge_state, tuple(checks), summary)

    code, out = runner.run(root, "mr", "view", "-F", "json", git_prefix=False)
    if code:
        detail = out.splitlines()[0] if out else "No merge request found for this branch."
        raise DbtError(f"glab mr view failed: {detail}")
    try:
        payload = json.loads(out)
    except ValueError as exc:
        raise DbtError("glab returned unreadable MR JSON output.") from exc
    checks = []
    pipeline = payload.get("head_pipeline") or payload.get("pipeline")
    if isinstance(pipeline, dict):
        checks.append(PrCheck(
            name=f"pipeline #{pipeline.get('id', '')}".strip(),
            status=str(pipeline.get("status") or "").upper(),
            url=str(pipeline.get("web_url") or ""),
        ))
    number = str(payload.get("iid") or payload.get("id") or "")
    title = str(payload.get("title") or "")
    url = str(payload.get("web_url") or "")
    state = str(payload.get("state") or "").upper()
    draft = bool(payload.get("draft") or payload.get("work_in_progress"))
    merge_state = str(payload.get("detailed_merge_status") or payload.get("merge_status") or "")
    summary = _format_pr_summary(host.kind, number, title, state, draft, merge_state, checks)
    return PrStatusReport(host.kind, number, title, url, state, draft, merge_state, tuple(checks), summary)


def _format_pr_summary(
    host: str,
    number: str,
    title: str,
    state: str,
    draft: bool,
    merge_state: str,
    checks: list[PrCheck],
) -> str:
    prefix = "PR" if host == "gh" else "MR"
    tag = f"{prefix} #{number}" if number else prefix
    flags = [state or "UNKNOWN"]
    if draft:
        flags.append("DRAFT")
    if merge_state:
        flags.append(merge_state)
    lines = [f"{tag}: {title} ({' · '.join(flags)})"]
    if checks:
        for chk in checks:
            outcome = chk.conclusion or chk.status or "UNKNOWN"
            lines.append(f"  [{outcome}] {chk.name}")
    else:
        lines.append("  No status checks reported.")
    return "\n".join(lines)
