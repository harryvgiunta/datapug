"""Local Git status, safe branch creation and file previews for the active project."""
from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from difflib import unified_diff
from pathlib import Path
from threading import Timer
from time import monotonic

from datapug.dbt import DbtError, _linked, _relative, _safe_root
from datapug.dbt_files import DbtFiles, _CONTROL_FILES, _EDITABLE, _EXCLUDED, _FILE_LIMIT
from datapug.dbt_run import _WindowsJob
from datapug.line_patch import changed_ranges


@dataclass(frozen=True)
class GitChange:
    xy: str
    path: str
    original: str = ""
    submodule: bool = False
    index_oid: str = ""


@dataclass(frozen=True)
class GitStatus:
    root: Path
    branch: str
    changes: tuple[GitChange, ...]
    home: Path | None = None
    head: str = ""
    ref: str = ""
    worktree_id: tuple[int, int, int] | None = None


_STATUS_LIMIT = 1024 * 1024
_PATCH_LIMIT = 128 * 1024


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
        pending = [root]
        visited: set[Path] = set()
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


def _snapshot(git: _Git, directory: Path, root: Path) -> GitStatus:
    git.prepare_status(root)
    code, output = git.run(root, "status", "--porcelain=v2", "--branch", "-z", "--no-ahead-behind",
                           "--find-renames", "--untracked-files=all", limit=_STATUS_LIMIT)
    if code:
        raise DbtError("Git could not read the working tree; its status is unknown.")
    changes = []
    oid = branch = b""
    records = iter(output.split(b"\0"))
    try:
        for row in records:
            if row.startswith(b"# branch.oid "):
                oid = row[len(b"# branch.oid "):]
            elif row.startswith(b"# branch.head "):
                branch = row[len(b"# branch.head "):]
            elif row.startswith(b"? "):
                changes.append(GitChange("??", os.fsdecode(row[2:])))
            elif row.startswith((b"1 ", b"2 ", b"u ")):
                splits = {b"1": 8, b"2": 9, b"u": 10}[row[:1]]
                fields = row.split(b" ", splits)
                changes.append(GitChange(fields[1].decode("ascii").replace(".", " "), os.fsdecode(fields[splits]),
                                         os.fsdecode(next(records)) if row.startswith(b"2 ") else "",
                                         fields[2].startswith(b"S"),
                                         fields[7].decode("ascii") if row[:1] != b"u" else ""))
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
    return GitStatus(root, display, tuple(changes), directory, head, ref, _worktree_id(root))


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


def _preview_path(directory: Path, root: Path, path: str, project: DbtFiles | None) -> bool:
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
        project = DbtFiles(directory) if os.path.lexists(directory / "dbt_project.yml") else None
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


def git_diff(project: DbtFiles, relative: str, draft: str) -> str:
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
    project = DbtFiles(home)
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
