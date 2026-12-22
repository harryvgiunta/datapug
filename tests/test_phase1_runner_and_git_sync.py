"""Phase 1 unit and TUI integration tests: Same-Terminal Command Runner, Git Sync & Publish, and Workspace Reconciliation."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from textual.widgets import Button, Input, OptionList, Select, Static, TextArea

from datapug.command_runner import (
    CommandRunnerError,
    CommandSpec,
    discover_project_tasks,
    parse_custom_command,
    run_command_interactive,
    run_command_streaming,
)
from datapug_dbt.dbt import DbtError
from datapug.git import (
    create_pull_request,
    detect_pr_host_cli,
    format_fetch_freshness,
    git_commit,
    git_fetch,
    git_pull_ff_only,
    git_push,
    git_stage_path,
    git_staged_diff,
    git_status,
    git_unstage_path,
    list_git_branches,
    pr_check_status,
    switch_git_branch,
)
from datapug.shadow_git import ShadowGit
from datapug.tui.app import DataPugApp
from datapug.tui.command_runner import TaskTrustScreen
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_native_tui import async_test


def _run_git(cwd: Path, *args: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="Test Author",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test Author",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    return subprocess.check_output(["git", *args], cwd=cwd, env=env, stderr=subprocess.STDOUT)


def _init_repo_with_remote(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a bare remote + working clone with an enclosing repo containing a nested dbt project."""
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _run_git(bare, "init", "--bare", "-b", "main")

    work = tmp_path / "work"
    _run_git(tmp_path, "clone", str(bare), str(work))
    _run_git(work, "config", "user.name", "Test Author")
    _run_git(work, "config", "user.email", "test@example.com")
    _run_git(work, "config", "core.autocrlf", "false")
    _run_git(work, "checkout", "-B", "main")

    dbt_root = project(work)  # work/project
    put(dbt_root, "models/orders.sql", "select 1 as id\n")
    put(work, "README.md", "# Enclosing repo\n")
    _run_git(work, "add", ".")
    _run_git(work, "commit", "-qm", "initial commit")
    _run_git(work, "push", "-u", "origin", "main")
    return bare, work, dbt_root


# ---------------------------------------------------------------------------
# Phase 1A: Command Runner core
# ---------------------------------------------------------------------------

def test_discover_project_tasks_and_trust_fingerprint_invalidation(tmp_path):
    root = project(tmp_path)
    makefile = put(root, "Makefile", ".PHONY: lint test\nlint:\n\techo lint\ntest:\n\techo test\n")
    put(root, "justfile", "check:\n    echo check\n_internal:\n    echo hidden\n")
    put(root, ".pre-commit-config.yaml", "repos: []\n")
    put(
        root,
        "pyproject.toml",
        '[tool.datapug.tasks]\nhello = { cmd = ["python", "-c", "print(1)"], mode = "non_interactive", description = "Say hi" }\n',
    )

    tasks = discover_project_tasks(root)
    by_name = {t.name: t for t in tasks}
    assert "make lint" in by_name and by_name["make lint"].project_defined
    assert "make test" in by_name
    assert "just check" in by_name and "just _internal" not in by_name
    assert "pre-commit run" in by_name and "pre-commit run --all-files" in by_name
    assert "hello" in by_name and by_name["hello"].mode == "non_interactive"

    fp_before = by_name["make test"].trust_fingerprint
    assert len(fp_before) == 64

    # Editing Makefile invalidates the trust fingerprint automatically.
    makefile.write_text(".PHONY: lint test\ntest:\n\techo tampered\n", encoding="utf-8")
    tasks_after = {t.name: t for t in discover_project_tasks(root)}
    assert tasks_after["make test"].trust_fingerprint != fp_before


def test_command_runner_streaming_cancel_and_trust_gate(tmp_path):
    root = project(tmp_path)
    target = put(root, "models/m1.sql", "select 1\n")

    # Project-defined task refused without explicit trust.
    untrusted = CommandSpec(
        argv=(sys.executable, "-c", "print('nope')"),
        cwd=root,
        mode="non_interactive",
        project_defined=True,
        trust_fingerprint="a" * 64,
    )
    with pytest.raises(CommandRunnerError, match="explicit trust"):
        asyncio.run(run_command_streaming(untrusted, trusted=False))

    # Streaming output sanitizes ANSI, detects file changes, and reports exit code.
    streamed: list[str] = []
    writer = CommandSpec(
        argv=(
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; "
            "print('\\x1b[31mhello\\x1b[0m'); "
            "Path('models/m1.sql').write_text('select 2\\n', encoding='utf-8'); "
            "sys.exit(0)",
        ),
        cwd=root,
        mode="non_interactive",
    )
    result = asyncio.run(run_command_streaming(writer, on_output=streamed.append, project_root=root, trusted=True))
    assert result.status == "success" and result.exit_code == 0
    assert streamed == ["hello"]
    assert result.changes.changed and "models/m1.sql" in result.changes.changed_paths
    assert target.read_text(encoding="utf-8") == "select 2\n"

    # Cancellation stops a long-running process cleanly.
    async def run_and_cancel():
        sleeper = CommandSpec(
            argv=(sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30)"),
            cwd=root,
            mode="non_interactive",
        )
        seen: list[str] = []
        started_event = asyncio.Event()

        def on_line(line: str) -> None:
            seen.append(line)
            if "started" in line:
                started_event.set()

        task = asyncio.create_task(run_command_streaming(sleeper, on_output=on_line, project_root=root))
        await asyncio.wait_for(started_event.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert seen == ["started"]

    asyncio.run(run_and_cancel())


def test_command_runner_interactive_suspend_handoff(tmp_path):
    root = project(tmp_path)
    model = put(root, "models/m1.sql", "select 10\n")
    events: list[str] = []

    @contextmanager
    def fake_suspend():
        events.append("suspend-enter")
        try:
            yield
        finally:
            events.append("suspend-exit")

    def fake_runner(spec: CommandSpec) -> int:
        events.append("run:" + spec.argv[0])
        model.write_text("select 20\n", encoding="utf-8")
        return 0

    spec = CommandSpec(argv=("make", "fix"), cwd=root, mode="interactive", project_defined=True, trust_fingerprint="b" * 64)
    with pytest.raises(CommandRunnerError, match="explicit trust"):
        run_command_interactive(spec, fake_suspend, project_root=root, trusted=False, runner=fake_runner)

    res = run_command_interactive(spec, fake_suspend, project_root=root, trusted=True, runner=fake_runner)
    assert events == ["suspend-enter", "run:make", "suspend-exit"]
    assert res.status == "success" and res.exit_code == 0
    assert res.changes.changed and "models/m1.sql" in res.changes.changed_paths


def test_parse_custom_command_handles_quotes():
    assert parse_custom_command('git commit -m "hello world"') == ("git", "commit", "-m", "hello world")
    with pytest.raises(CommandRunnerError):
        parse_custom_command("   ")


# ---------------------------------------------------------------------------
# Phase 1B: Git Sync & Publish core
# ---------------------------------------------------------------------------

def test_git_daily_loop_fetch_branch_ff_only_stage_commit_push_and_hooks(tmp_path):
    bare, work, dbt_root = _init_repo_with_remote(tmp_path)

    # Initial status reports repo, branch, remote, upstream, ahead/behind, and freshness.
    st = git_status(dbt_root)
    assert st is not None
    assert st.root == work and st.branch == "main"
    assert st.remote == "origin" and st.upstream == "origin/main"
    assert (st.ahead, st.behind) == (0, 0)

    # Fetch updates FETCH_HEAD freshness.
    fetch_res = git_fetch(dbt_root, st)
    assert fetch_res.ok
    st = git_status(dbt_root)
    assert st is not None and st.fetch_freshness is not None
    assert "fetched" in format_fetch_freshness(st.fetch_freshness)

    # Stage, inspect staged diff, unstage, re-stage, and commit with a REAL pre-commit hook!
    hook_marker = work / "hook-ran.txt"
    hook = work / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    # Use python via sh shebang-safe POSIX/Git-Bash command on Windows and POSIX.
    hook.write_text("#!/bin/sh\necho hook_ok > hook-ran.txt\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)

    put(dbt_root, "models/orders.sql", "select 2 as id\n")
    st = git_status(dbt_root)
    assert st is not None
    assert git_stage_path(dbt_root, st, "project/models/orders.sql").ok

    st = git_status(dbt_root)
    assert st is not None
    staged_patch = git_staged_diff(dbt_root, st)
    assert "-select 1 as id" in staged_patch and "+select 2 as id" in staged_patch

    assert git_unstage_path(dbt_root, st, "project/models/orders.sql").ok
    st = git_status(dbt_root)
    assert st is not None and git_staged_diff(dbt_root, st) == "No staged changes."

    assert git_stage_path(dbt_root, st, "project/models/orders.sql").ok
    st = git_status(dbt_root)
    assert st is not None
    commit_res = git_commit(dbt_root, st, "update orders model")
    assert commit_res.ok
    assert hook_marker.is_file() and "hook_ok" in hook_marker.read_text(encoding="utf-8")

    # Ahead count is now +1; push brings it back to 0.
    st = git_status(dbt_root)
    assert st is not None and st.ahead == 1 and st.behind == 0
    push_res = git_push(dbt_root, st)
    assert push_res.ok
    st = git_status(dbt_root)
    assert st is not None and (st.ahead, st.behind) == (0, 0)

    # Advance remote via a second clone -> fetch -> behind=1 -> pull --ff-only succeeds.
    other = tmp_path / "other"
    _run_git(tmp_path, "clone", str(bare), str(other))
    _run_git(other, "config", "user.name", "Other")
    _run_git(other, "config", "user.email", "other@example.com")
    put(other / "project", "models/orders.sql", "select 3 as id\n")
    _run_git(other, "commit", "-qam", "remote update")
    _run_git(other, "push", "origin", "main")

    assert git_fetch(dbt_root, st).ok
    st = git_status(dbt_root)
    assert st is not None and st.behind == 1
    pull_ok = git_pull_ff_only(dbt_root, st)
    assert pull_ok.ok
    assert (dbt_root / "models/orders.sql").read_text(encoding="utf-8") == "select 3 as id\n"

    # Diverge local and remote -> pull --ff-only halts cleanly without mutating HEAD!
    put(dbt_root, "models/orders.sql", "select 4 as id\n")
    _run_git(work, "commit", "-qam", "local diverge")
    put(other / "project", "models/orders.sql", "select 5 as id\n")
    _run_git(other, "commit", "-qam", "remote diverge")
    _run_git(other, "push", "origin", "main")

    st = git_status(dbt_root)
    assert st is not None
    head_before = st.head
    assert git_fetch(dbt_root, st).ok
    st = git_status(dbt_root)
    assert st is not None and (st.ahead, st.behind) == (1, 1)
    diverged = git_pull_ff_only(dbt_root, st)
    assert not diverged.ok and diverged.diverged and diverged.needs_interactive
    st_after = git_status(dbt_root)
    assert st_after is not None and st_after.head == head_before

    # Switch branch & publish new branch with -u.
    _run_git(work, "branch", "feature/demo")
    branches = list_git_branches(dbt_root, st_after)
    assert any(b.name == "feature/demo" for b in branches)
    sw = switch_git_branch(dbt_root, st_after, "feature/demo")
    assert sw.ok
    st_feat = git_status(dbt_root)
    assert st_feat is not None and st_feat.branch == "feature/demo" and not st_feat.upstream
    pub = git_push(dbt_root, st_feat)
    assert pub.ok and "Published" in pub.message
    st_pub = git_status(dbt_root)
    assert st_pub is not None and st_pub.upstream == "origin/feature/demo"


def test_pr_host_cli_create_and_checks(tmp_path, monkeypatch):
    bare, work, dbt_root = _init_repo_with_remote(tmp_path)
    _run_git(work, "remote", "set-url", "origin", "https://github.com/org/analytics.git")
    st = git_status(dbt_root)
    assert st is not None

    fake_gh = tmp_path / ("gh.cmd" if os.name == "nt" else "gh")
    helper = tmp_path / "fake_gh.py"
    helper.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['pr', 'create']:\n"
        "    print('https://github.com/org/analytics/pull/42')\n"
        "elif args[:2] == ['pr', 'view']:\n"
        "    print(json.dumps({\n"
        "        'number': 42, 'title': 'Add orders', 'url': 'https://github.com/org/analytics/pull/42',\n"
        "        'state': 'OPEN', 'isDraft': False, 'mergeStateStatus': 'CLEAN',\n"
        "        'statusCheckRollup': [{'name': 'dbt-ci', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'}]\n"
        "    }))\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        fake_gh.write_text(f'@"{sys.executable}" "{helper}" %*\r\n', encoding="utf-8")
    else:
        fake_gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{helper}" "$@"\n', encoding="utf-8")
        fake_gh.chmod(0o755)

    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: str(fake_gh) if name == "gh" else (None if name == "glab" else real_which(name)),
    )

    host = detect_pr_host_cli(dbt_root, st)
    assert host is not None and host.kind == "gh"

    created = create_pull_request(dbt_root, st, title="Add orders", body="Details")
    assert created.host == "gh" and created.url == "https://github.com/org/analytics/pull/42"

    report = pr_check_status(dbt_root, st)
    assert report.number == "42" and report.state == "OPEN"
    assert len(report.checks) == 1 and report.checks[0].name == "dbt-ci" and report.checks[0].conclusion == "SUCCESS"
    assert "[SUCCESS] dbt-ci" in report.summary


def test_shadow_git_reconciles_repo_kind_transition(tmp_path):
    root = project(tmp_path)
    put(root, "models/m1.sql", "select 1\n")
    shadow = ShadowGit(root, cache_dir=tmp_path / "cache")
    assert not shadow.is_real_git
    _run_git(root, "init", "-b", "main")
    _run_git(root, "add", ".")
    _run_git(root, "commit", "-qm", "init")
    delta = shadow.reconcile_repository_state()
    assert delta.repo_kind_changed and delta.is_real_git and shadow.is_real_git


# ---------------------------------------------------------------------------
# Phase 1 TUI Integration: Suspend/Resume, Trust Prompt, Git Sync & Reconciliation
# ---------------------------------------------------------------------------

@async_test
async def test_tui_interactive_suspend_and_reconciliation_preserves_dirty_drafts(tmp_path):
    bare, work, dbt_root = _init_repo_with_remote(tmp_path)
    clean_model = put(dbt_root, "models/orders.sql", "select 1 as id\n")
    dirty_model = put(dbt_root, "models/customers.sql", "select 10 as cid\n")
    _run_git(work, "add", ".")
    _run_git(work, "commit", "-qm", "add customers")

    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=dbt_root))
    suspended = []

    @contextmanager
    def fake_suspend():
        suspended.append("entered")
        try:
            yield
        finally:
            suspended.append("exited")

    def fake_interactive_runner(spec: CommandSpec) -> int:
        # Simulate external command mutating both files on disk while TUI is suspended.
        clean_model.write_text("select 99 as id\n", encoding="utf-8", newline="\n")
        dirty_model.write_text("select 888 as cid\n", encoding="utf-8", newline="\n")
        return 0

    async with app.run_test(size=(130, 42)) as pilot:
        app.open_dbt_file(str(dbt_root), "models/customers.sql")
        await app.workers.wait_for_complete()
        dirty_page_id = app._document_identity
        # Make customers.sql dirty in editor (without saving to disk).
        app.editor.load_text("select 777 as cid\n")
        # Pause briefly, then open clean orders.sql as active page.
        app.open_dbt_file(str(dbt_root), "models/orders.sql")
        await app.workers.wait_for_complete()
        assert app.editor.text == "select 1 as id\n"

        # Restore disk copy of dirty_model to original before runner so dirty state is preserved cleanly.
        # (Autosave may have written customers.sql; force a genuine dirty delta on its stored page.)
        for page in app.session.workspace["pages"]:
            if page["id"] == dirty_page_id:
                page["document"] = "select 777 as cid -- unsaved\n"
                page["dbt_file"]["revision"] = "0" * 64

        spec = CommandSpec(argv=("make", "regen"), cwd=dbt_root, mode="interactive", label="make regen")
        app.execute_command_spec(spec, trusted=True, suspend_factory=fake_suspend, interactive_runner=fake_interactive_runner)
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert suspended == ["entered", "exited"]
        # Active clean page was reloaded from disk automatically!
        assert app.editor.text == "select 99 as id\n"
        # Dirty page was NOT overwritten!
        dirty_page = next(p for p in app.session.workspace["pages"] if p["id"] == dirty_page_id)
        assert dirty_page["document"] == "select 777 as cid -- unsaved\n"
        # Interactive run was logged in RunsPanel.
        assert app.runs.records and "[terminal]" in app.runs.records[0].label


@async_test
async def test_tui_project_task_requires_trust_prompt_and_persists_fingerprint(tmp_path):
    root = project(tmp_path)
    put(root, "Makefile", "hello:\n\techo hi\n")
    tasks = discover_project_tasks(root)
    make_task = next(t for t in tasks if t.name == "make hello")

    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    ran_count = 0

    @contextmanager
    def fake_suspend():
        yield

    def fake_runner(spec: CommandSpec) -> int:
        nonlocal ran_count
        ran_count += 1
        return 0

    async with app.run_test(size=(120, 38)) as pilot:
        spec = CommandSpec(
            argv=make_task.argv,
            cwd=make_task.cwd,
            mode="interactive",
            label=make_task.name,
            project_defined=True,
            trust_fingerprint=make_task.trust_fingerprint,
            source_file=make_task.source_file,
        )
        # First invocation opens TaskTrustScreen; cancelling must NOT execute.
        app.execute_command_spec(spec, suspend_factory=fake_suspend, interactive_runner=fake_runner)
        await pilot.pause()
        assert isinstance(app.screen, TaskTrustScreen)
        assert await pilot.click("#task-trust-cancel")
        await pilot.pause()
        assert ran_count == 0

        # Second invocation: click "Trust for workspace" -> runs and persists trust.
        app.execute_command_spec(spec, suspend_factory=fake_suspend, interactive_runner=fake_runner)
        await pilot.pause()
        assert isinstance(app.screen, TaskTrustScreen)
        assert await pilot.click("#task-trust-workspace")
        await pilot.pause()
        assert ran_count == 1
        assert app.session.is_task_trusted(make_task.trust_fingerprint)

        # Third invocation with same fingerprint runs immediately without trust prompt.
        app.execute_command_spec(spec, suspend_factory=fake_suspend, interactive_runner=fake_runner)
        await pilot.pause()
        assert not isinstance(app.screen, TaskTrustScreen)
        assert ran_count == 2


@async_test
async def test_tui_git_status_branch_switch_reconciles_open_editor(tmp_path):
    bare, work, dbt_root = _init_repo_with_remote(tmp_path)
    # Create an alternate branch with different model SQL.
    _run_git(work, "checkout", "-b", "alt-branch")
    put(dbt_root, "models/orders.sql", "select 42 as alt_id\n")
    _run_git(work, "commit", "-qam", "alt version")
    _run_git(work, "checkout", "main")

    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=dbt_root))
    async with app.run_test(size=(130, 44)) as pilot:
        app.open_dbt_file(str(dbt_root), "models/orders.sql")
        await app.workers.wait_for_complete()
        assert app.editor.text == "select 1 as id\n"

        await pilot.press("alt+g")
        await app.workers.wait_for_complete()
        await pilot.pause()
        meta = str(app.screen.query_one("#git-meta", Static).content)
        assert "origin/main" in meta
        branch_select = app.screen.query_one("#git-branch-select", Select)
        branch_select.value = "local:alt-branch"
        assert await pilot.click("#git-switch-branch")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("escape")
        await app.workers.wait_for_complete()

        # Enclosing-repo branch switch reconciled the clean open editor buffer!
        assert app.editor.text == "select 42 as alt_id\n"
        assert "alt-branch" in str(app.git_badge.label)


def test_command_runner_resolves_bare_executable_from_env_overrides_and_venv_dir(tmp_path):
    from datapug.command_runner import apply_dbt_runtime_to_spec, build_command_env, resolve_dbt_command_context
    from datapug_dbt.dbt_profiles import DbtTargetSettings

    root = project(tmp_path, extra={"profile": "demo"})
    venv = tmp_path / "custom_venv"
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True)
    helper = tmp_path / "custom_tool_impl.py"
    helper.write_text("import os, sys; print('FROM_VENV:' + os.environ.get('VIRTUAL_ENV', ''))\n", encoding="utf-8")

    if os.name == "nt":
        tool = bin_dir / "datapug_fake_cli.cmd"
        tool.write_text(f'@"{sys.executable}" "{helper}" %*\r\n', encoding="utf-8")
    else:
        tool = bin_dir / "datapug_fake_cli"
        tool.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{helper}" "$@"\n', encoding="utf-8")
        tool.chmod(0o755)

    # build_command_env accepts a venv root directory (not just an executable path) and sets Scripts/bin + VIRTUAL_ENV.
    overrides = build_command_env(runtime_path=str(venv), base_env={"PATH": ""})
    assert overrides["VIRTUAL_ENV"] == str(venv.resolve())
    assert str(bin_dir.resolve()) in overrides["PATH"]

    # run_command_streaming resolves bare executable via env_overrides["PATH"], NOT parent PATH!
    spec = CommandSpec(
        argv=("datapug_fake_cli",),
        cwd=root,
        mode="non_interactive",
        env_overrides=overrides,
    )
    streamed: list[str] = []
    result = asyncio.run(run_command_streaming(spec, on_output=streamed.append, project_root=root, trusted=True))
    assert result.status == "success" and result.exit_code == 0
    assert any(f"FROM_VENV:{venv.resolve()}" in line for line in streamed)

    # resolve_dbt_command_context discovers profiles.yml + default target + bundled/auto runtime and routes bare `dbt`.
    put(
        root,
        "profiles.yml",
        "demo:\n"
        "  target: analytics_dev\n"
        "  outputs:\n"
        "    analytics_dev:\n"
        "      type: postgres\n"
        "      host: 127.0.0.1\n"
        "      port: 5432\n"
        "      user: dev\n"
        "      password: ''\n"
        "      dbname: app\n"
        "      schema: dbt_dev\n",
    )
    ctx = resolve_dbt_command_context(root, target_settings=DbtTargetSettings())
    assert ctx.target_name == "analytics_dev"
    assert Path(ctx.profiles_dir) == root.resolve()
    assert ctx.runtime_label and ctx.runtime_argv
    assert ctx.overrides_dict()["DBT_TARGET"] == "analytics_dev"
    assert Path(ctx.overrides_dict()["DBT_PROFILES_DIR"]) == root.resolve()

    dbt_spec = apply_dbt_runtime_to_spec(CommandSpec(argv=("dbt", "--version"), cwd=root), ctx)
    assert dbt_spec.argv[:len(ctx.runtime_argv)] == ctx.runtime_argv
    assert dbt_spec.argv[-1] == "--version"


def test_terminal_dbt_uses_project_uv_without_treating_uv_as_a_venv(tmp_path, monkeypatch):
    from datapug_dbt import dbt_run
    from datapug.command_runner import apply_dbt_runtime_to_spec, resolve_dbt_command_context

    root = project(tmp_path)
    put(root, ".datapug.toml", '[dbt]\nruntime = ["uv", "run", "dbt"]\n')
    uv = tmp_path / "tools" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    uv.parent.mkdir(parents=True)
    uv.touch()
    monkeypatch.setattr(os, "get_exec_path", lambda: [str(uv.parent)])
    monkeypatch.setattr(dbt_run, "_native_dbt", lambda path: path == uv)
    ctx = resolve_dbt_command_context(root)
    assert "VIRTUAL_ENV" not in ctx.overrides_dict()
    spec = apply_dbt_runtime_to_spec(CommandSpec(argv=("dbt", "run", "--select", "tag:daily"), cwd=root), ctx)
    assert spec.argv == (str(uv), "run", "dbt", "run", "--select", "tag:daily")
    assert spec.env_overrides is not None
    assert spec.env_overrides["UV_NO_ENV_FILE"] == "1"
    assert spec.env_overrides["UV_WORKING_DIR"] == str(root)
    assert "VIRTUAL_ENV" in spec.env_unset and "UV_PROJECT" in spec.env_unset
    other = apply_dbt_runtime_to_spec(CommandSpec(argv=("uv", "run", "lint"), cwd=root), ctx)
    assert "UV_WORKING_DIR" not in (other.env_overrides or {})
    assert not other.env_unset


@async_test
async def test_tui_command_runner_displays_resolved_dbt_runtime_and_target(tmp_path):
    from datapug.tui.command_runner import CommandRunnerScreen

    root = project(tmp_path, extra={"profile": "demo"})
    put(
        root,
        "profiles.yml",
        "demo:\n"
        "  target: dev_pg\n"
        "  outputs:\n"
        "    dev_pg:\n"
        "      type: postgres\n"
        "      host: 127.0.0.1\n"
        "      port: 5432\n"
        "      user: dev\n"
        "      password: ''\n"
        "      dbname: app\n"
        "      schema: dbt_dev\n",
    )
    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    async with app.run_test(size=(130, 44)) as pilot:
        app.action_run_terminal_command()
        await pilot.pause()
        assert isinstance(app.screen, CommandRunnerScreen)
        summary = str(app.screen.query_one("#cmd-env-summary", Static).content)
        assert "dbt runtime:" in summary
        assert "target: dev_pg" in summary
        await pilot.press("escape")


def test_git_stage_all_unstage_all_and_safe_discard(tmp_path):
    from datapug.git import git_discard_path, git_stage_all, git_unstage_all

    _, work, dbt_root = _init_repo_with_remote(tmp_path)
    put(dbt_root, "models/orders.sql", "select 2 as id\n")
    put(dbt_root, "models/extra.sql", "select 99 as extra\n")

    st = git_status(dbt_root)
    assert st is not None and len(st.changes) == 2

    # Discard refuses untracked files without deleting them!
    untracked_res = git_discard_path(dbt_root, st, "project/models/extra.sql", xy="??")
    assert not untracked_res.ok and "untracked" in untracked_res.message.lower()
    assert (dbt_root / "models/extra.sql").is_file()

    # Stage All stages both modified and untracked files.
    assert git_stage_all(dbt_root, st).ok
    st_staged = git_status(dbt_root)
    assert st_staged is not None
    assert all(c.xy != "??" and c.xy[0] != " " for c in st_staged.changes)

    # Discard refuses staged-only file (no unstaged worktree edit).
    staged_only = git_discard_path(dbt_root, st_staged, "project/models/orders.sql", xy="M ")
    assert not staged_only.ok and "unstage" in staged_only.message.lower()

    # Unstage All unstages everything without losing working tree edits.
    assert git_unstage_all(dbt_root, st_staged).ok
    st_unstaged = git_status(dbt_root)
    assert st_unstaged is not None
    assert all(c.xy == "??" or c.xy[0] == " " for c in st_unstaged.changes)
    assert (dbt_root / "models/orders.sql").read_text(encoding="utf-8") == "select 2 as id\n"

    # Discard restores tracked working-tree modification cleanly.
    discard_ok = git_discard_path(dbt_root, st_unstaged, "project/models/orders.sql", xy=" M")
    assert discard_ok.ok
    assert (dbt_root / "models/orders.sql").read_text(encoding="utf-8") == "select 1 as id\n"


@async_test
async def test_tui_git_status_stage_all_discard_remote_picker_draft_warning_and_prefilled_terminal(tmp_path, monkeypatch):
    from datapug.tui.command_runner import CommandRunnerScreen
    from datapug.tui.git_status import GitDiscardConfirmScreen, GitStatusScreen

    bare, work, dbt_root = _init_repo_with_remote(tmp_path)
    # Add a second remote to verify multi-remote picker appears.
    bare2 = tmp_path / "upstream.git"
    bare2.mkdir()
    _run_git(bare2, "init", "--bare", "-b", "main")
    _run_git(work, "remote", "add", "upstream", str(bare2))

    # Create divergence on main so Pull (--ff-only) suggests `git pull --rebase`.
    other = tmp_path / "other"
    _run_git(tmp_path, "clone", str(bare), str(other))
    _run_git(other, "config", "user.name", "Other")
    _run_git(other, "config", "user.email", "other@example.com")
    put(other / "project", "models/orders.sql", "select 500 as id\n")
    _run_git(other, "commit", "-qam", "remote diverge")
    _run_git(other, "push", "origin", "main")

    put(dbt_root, "models/orders.sql", "select 200 as id\n")
    _run_git(work, "commit", "-qam", "local diverge")
    _run_git(work, "fetch", "origin")

    # Modify tracked file on disk for Stage All / Discard testing.
    put(dbt_root, "models/orders.sql", "select 300 as id\n")

    # Simulate missing gh/glab to verify disabled PR hint.
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: None if name in {"gh", "glab"} else real_which(name, *a, **kw))

    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=dbt_root))
    async with app.run_test(size=(130, 44)) as pilot:
        app.open_dbt_file(str(dbt_root), "models/orders.sql")
        await app.workers.wait_for_complete()
        # Simulate an unsaved editor draft diverging from saved disk revision.
        app._dbt_file["revision"] = "0" * 64

        await pilot.press("alt+g")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, GitStatusScreen)

        # Unsaved draft banner & multi-remote picker & missing PR CLI hint all visible!
        draft_warn = app.screen.query_one("#git-draft-warning", Static)
        assert draft_warn.display and "models/orders.sql" in str(draft_warn.content)
        remote_select = app.screen.query_one("#git-remote-select", Select)
        assert app.screen.query_one("#git-remote-row").display
        assert remote_select.value in {"origin", "upstream"}
        assert "install gh or glab" in str(app.screen.query_one("#git-meta", Static).content)
        assert app.screen.query_one("#git-pr-create", Button).disabled

        # Stage All -> Unstage All -> Discard (Cancel then Confirm).
        assert await pilot.click("#git-stage-all")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen.query_one("#git-stage-all", Button).disabled
        assert not app.screen.query_one("#git-unstage-all", Button).disabled

        assert await pilot.click("#git-unstage-all")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert not app.screen.query_one("#git-discard", Button).disabled

        # Discard -> Cancel keeps edits; Discard -> Confirm restores tracked file on disk!
        assert await pilot.click("#git-discard")
        await pilot.pause()
        assert isinstance(app.screen, GitDiscardConfirmScreen)
        assert await pilot.click("#dbt-close")
        await pilot.pause()
        assert (dbt_root / "models/orders.sql").read_text(encoding="utf-8") == "select 300 as id\n"

        assert await pilot.click("#git-discard")
        await pilot.pause()
        assert isinstance(app.screen, GitDiscardConfirmScreen)
        assert await pilot.click("#git-discard-confirm")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert (dbt_root / "models/orders.sql").read_text(encoding="utf-8") == "select 200 as id\n"

        # Diverged Pull (--ff-only) -> Terminal… prefills `git pull --rebase`!
        assert await pilot.click("#git-pull")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "git pull --rebase" in str(app.screen.query_one("#dbt-message", Static).content)

        assert await pilot.click("#git-terminal")
        await pilot.pause()
        assert isinstance(app.screen, CommandRunnerScreen)
        assert app.screen.query_one("#cmd-input", Input).value == "git pull --rebase"
        await pilot.press("escape")


def test_command_runner_cwd_relative_exe_invalid_runtime_refusal_and_unique_nested_task_ids(tmp_path):
    from datapug.command_runner import apply_dbt_runtime_to_spec, resolve_dbt_command_context

    # 1. Nested repo + nested dbt project both defining `make test` produce unique task IDs.
    enclosing = tmp_path / "repo"
    enclosing.mkdir()
    put(enclosing, "Makefile", "test:\n\techo root\n")
    nested = project(enclosing)
    put(nested, "Makefile", "test:\n\techo nested\n")
    tasks = discover_project_tasks(nested, enclosing)
    ids = [t.id for t in tasks]
    assert len(ids) == len(set(ids)) and len(tasks) == 2

    # 2. Relative executable path resolves against spec.cwd, not process cwd!
    helper = nested / "scripts" / "say_hi.py"
    helper.parent.mkdir(parents=True, exist_ok=True)
    helper.write_text("print('REL_OK')\n", encoding="utf-8")
    if os.name == "nt":
        rel_tool = nested / "scripts" / "run_hi.cmd"
        rel_tool.write_text(f'@"{sys.executable}" "{helper}" %*\r\n', encoding="utf-8")
        rel_arg = "./scripts/run_hi.cmd"
    else:
        rel_tool = nested / "scripts" / "run_hi.sh"
        rel_tool.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{helper}" "$@"\n', encoding="utf-8")
        rel_tool.chmod(0o755)
        rel_arg = "./scripts/run_hi.sh"

    lines: list[str] = []
    res = asyncio.run(run_command_streaming(CommandSpec(argv=(rel_arg,), cwd=nested), on_output=lines.append, trusted=True))
    assert res.status == "success" and any("REL_OK" in line for line in lines)

    # 3. Invalid explicit dbt runtime override refuses bare `dbt` instead of falling back to PATH.
    bad_ctx = resolve_dbt_command_context(nested, runtime_override=str(tmp_path / "does_not_exist"))
    assert bad_ctx.runtime_error
    with pytest.raises(CommandRunnerError, match="Invalid dbt runtime override"):
        apply_dbt_runtime_to_spec(CommandSpec(argv=("dbt", "--version"), cwd=nested), bad_ctx)
    # Unrelated commands (e.g. git status) still proceed without breaking.
    git_spec = apply_dbt_runtime_to_spec(CommandSpec(argv=("git", "status"), cwd=nested), bad_ctx)
    assert git_spec.argv == ("git", "status")


@pytest.mark.parametrize("mode", ["interactive", "non_interactive"])
@async_test
async def test_tui_terminal_dbt_protection_on_launch_and_rerun(tmp_path, monkeypatch, mode):
    from datapug_dbt.dbt_profiles import DbtTargetSettings

    for key in ("DBT_PROJECT_DIR", "DBT_PROFILE", "DBT_PROFILES_DIR", "DBT_TARGET"):
        monkeypatch.delenv(key, raising=False)
    root = project(tmp_path, extra={"profile": "demo"})
    put(root, "profiles.yml", "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres}\n    prod: {type: postgres}\n")
    profile = DbtTargetSettings(str(root)).profile(root, {"profile": "demo"})
    assert profile is not None
    dev, prod = profile.select("dev"), profile.select("prod")
    # Use Python as the configured executable: `dbt run` executes this local script, never dbt.
    marker = tmp_path / "launches"
    put(root, "run", f"import os\nwith open({str(marker)!r}, 'a') as f:\n    print(os.environ['DBT_TARGET'], file=f)\n")
    put(root, ".datapug.toml", '[tasks]\nrun = ["dbt", "run"]\n')
    task = next(t for t in discover_project_tasks(root) if t.argv == ("dbt", "run"))
    spec = CommandSpec(task.argv, root, mode, project_defined=True, source_file=task.source_file,
                       trust_fingerprint=task.trust_fingerprint)
    session = Session(data_dir=tmp_path / "ws", dbt_root=root)
    app = DataPugApp(session)
    handoffs = []

    @contextmanager
    def suspend():
        handoffs.append(mode)
        yield

    def run_in_terminal(command: CommandSpec) -> int:
        # Headless Textual has no inheritable console handles on Windows. Give the real
        # child its own standard streams while keeping the routed argv and environment.
        env = {**os.environ, **(command.env_overrides or {})}
        return subprocess.run(command.argv, cwd=command.cwd, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=15, check=True).returncode

    async with app.run_test(size=(130, 44)) as pilot:
        # Let the initial destination lookup finish before replacing the runtime.
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert app.set_dbt_project_dir(str(root), runtime_path=sys.executable)
        await pilot.pause()
        await app.workers.wait_for_complete()
        session.save_workspace(protected_dbt_outputs={prod.protection_key: True})
        # The CLI-selected output is protected, even though the workspace default is not.
        app.execute_command_spec(CommandSpec(("DBT.exe", "run", "--target", "prod"), root, mode),
                                 suspend_factory=suspend, interactive_runner=run_in_terminal)
        assert "PROTECTED" in str(app.query_one("#status", Static).content)
        assert not app.runs.records and not handoffs and not marker.exists()

        app.execute_command_spec(spec, suspend_factory=suspend, interactive_runner=run_in_terminal)
        await pilot.pause()
        assert isinstance(app.screen, TaskTrustScreen)
        assert await pilot.click("#task-trust-workspace")
        await pilot.pause()
        await app.workers.wait_for_complete()
        record, = app.runs.records
        assert record.status == "success" and marker.read_text().splitlines() == ["dev"]
        assert session.is_task_trusted(task.trust_fingerprint)

        session.save_workspace(protected_dbt_outputs={dev.protection_key: True})
        app.runs.rerun(record.id)
        assert "PROTECTED" in str(app.query_one("#status", Static).content)
        assert [r.id for r in app.runs.records] == [record.id] and not app.runs.busy
        assert handoffs == ([mode] if mode == "interactive" else [])
        assert marker.read_text().splitlines() == ["dev"]

        # An unrelated executable still inherits the environment, even with a protected default.
        app.execute_command_spec(CommandSpec((sys.executable, "run"), root, mode),
                                 suspend_factory=suspend, interactive_runner=run_in_terminal)
        await app.workers.wait_for_complete()
        assert marker.read_text().splitlines() == ["dev", "dev"]


def test_terminal_dbt_protection_resolves_output_identity_and_overrides(tmp_path, monkeypatch):
    from datapug.command_runner import apply_dbt_runtime_to_spec, resolve_dbt_command_context
    from datapug_dbt.dbt_profiles import DbtTargetSettings

    monkeypatch.delenv("DBT_PROFILE", raising=False)
    monkeypatch.delenv("DBT_PROJECT_DIR", raising=False)
    root = project(tmp_path, extra={"profile": "demo"})
    profiles = "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres}\n    prod: {type: postgres}\n"
    put(root, "profiles.yml", profiles)
    put(root, "other/profiles.yml", profiles.replace("demo:", "private:"))
    put(root, "other/dbt_project.yml", "name: other\nprofile: private\n")
    ctx = resolve_dbt_command_context(root, target_settings=DbtTargetSettings(str(root)))
    target = DbtTargetSettings("other", "prod").resolve(root, {"profile": "private"})
    assert target is not None
    session = Session(data_dir=tmp_path / "ws", dbt_root=root)
    session.save_workspace(protected_dbt_outputs={target.protection_key: True})
    for argv, env in (
        (("dbt", "run", "--project-dir", "other", "--profiles-dir=other", "-tprod"), {}),
        (("dbt", "-t", "prod", "run", "--profile=private"), {"DBT_PROFILES_DIR": "other"}),
        (("dbt", "run"), {"DBT_PROFILE": "private", "DBT_PROFILES_DIR": "other", "DBT_TARGET": "prod"}),
    ):
        spec = CommandSpec(argv, root, env_overrides=env)
        with pytest.raises(CommandRunnerError, match="PROTECTED"):
            apply_dbt_runtime_to_spec(spec, ctx, guard=session.check_dbt_dispatch)
    # The same target name under another profile and directory isn't protected.
    spec = CommandSpec(("dbt", "run", "--target=prod"), root, env_overrides={"DBT_PROFILE": "demo"})
    routed = apply_dbt_runtime_to_spec(spec, ctx, guard=session.check_dbt_dispatch)
    assert routed.argv == (*ctx.runtime_argv, "run", "--target=prod")
    for flags in (("-t", "prod", "--target=dev"), ("--log-path", "--target=dev"), ("--target=missing",)):
        with pytest.raises(CommandRunnerError):
            apply_dbt_runtime_to_spec(CommandSpec(("dbt", "run", *flags), root), ctx, guard=session.check_dbt_dispatch)
    if os.name == "nt":
        spec = CommandSpec(("dbt", "run"), root, env_overrides={
            "DBT_PROFILE": "private", "dbt_profiles_dir": "other", "dbt_target": "prod",
        })
        with pytest.raises(CommandRunnerError, match="PROTECTED"):
            apply_dbt_runtime_to_spec(spec, ctx, guard=session.check_dbt_dispatch)


@async_test
async def test_tui_command_rerun_revalidates_modified_task_trust_and_current_target(tmp_path):
    from datapug_dbt.dbt_profiles import DbtTargetSettings

    root = project(tmp_path, extra={"profile": "demo"})
    put(
        root,
        "profiles.yml",
        "demo:\n  target: dev\n  outputs:\n    dev:\n      type: postgres\n      dbname: a\n      schema: s1\n"
        "    staging:\n      type: postgres\n      dbname: b\n      schema: s2\n",
    )
    makefile = put(root, "Makefile", "check:\n\techo v1\n")
    task = next(t for t in discover_project_tasks(root) if t.name == "make check")

    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    observed_targets: list[str] = []

    @contextmanager
    def fake_suspend():
        yield

    def fake_runner(spec: CommandSpec) -> int:
        observed_targets.append((spec.env_overrides or {}).get("DBT_TARGET", ""))
        return 0

    async with app.run_test(size=(130, 44)) as pilot:
        spec = CommandSpec(
            argv=task.argv,
            cwd=task.cwd,
            mode="interactive",
            label=task.name,
            project_defined=True,
            trust_fingerprint=task.trust_fingerprint,
            source_file=task.source_file,
        )
        # First run: trust for workspace -> executes with target=dev.
        app.execute_command_spec(spec, suspend_factory=fake_suspend, interactive_runner=fake_runner)
        await pilot.pause()
        assert isinstance(app.screen, TaskTrustScreen)
        assert await pilot.click("#task-trust-workspace")
        await pilot.pause()
        assert observed_targets == ["dev"]
        run_id = app.runs.records[0].id

        # Switch workspace target override to `staging` -> Rerun must pick up `staging` (not stale `dev`)!
        app.set_dbt_project_dir(str(root), target_settings=DbtTargetSettings(str(root), "staging"))
        await app.workers.wait_for_complete()
        app.runs.rerun(run_id)
        await pilot.pause()
        assert observed_targets == ["dev", "staging"]

        # Tamper with Makefile after approval -> Rerun MUST re-prompt TaskTrustScreen instead of silently running!
        makefile.write_text("check:\n\techo tampered\n", encoding="utf-8")
        app.runs.rerun(app.runs.records[0].id)
        await pilot.pause()
        assert isinstance(app.screen, TaskTrustScreen)
        assert await pilot.click("#task-trust-cancel")
        await pilot.pause()
        assert len(observed_targets) == 2


def test_pr_creation_revalidates_branch_and_remote_urls_sanitize_credentials(tmp_path):
    from datapug.git import create_pull_request, git_remote_urls

    _, work, dbt_root = _init_repo_with_remote(tmp_path)
    _run_git(work, "remote", "add", "fork", "https://user:supersecret@github.com/org/fork.git")
    _run_git(work, "remote", "add", "tokenremote", "https://ghp_secrettoken123@github.com/org/tok.git")
    status = git_status(dbt_root)
    assert status is not None

    urls = git_remote_urls(dbt_root, status)
    assert urls["fork"] == "https://***:***@github.com/org/fork.git"
    assert urls["tokenremote"] == "https://***@github.com/org/tok.git"
    assert "supersecret" not in str(urls) and "ghp_secrettoken123" not in str(urls)

    # Switch branch after capturing status -> create_pull_request MUST refuse stale branch snapshot!
    _run_git(work, "checkout", "-b", "other-branch")
    with pytest.raises(DbtError, match="branch or HEAD changed"):
        create_pull_request(dbt_root, status, title="Stale branch PR")


@async_test
async def test_tui_git_dialog_shows_sanitized_remote_url_and_conflict_recovery_hint(tmp_path):
    from datapug.tui.git_status import GitStatusScreen

    _, work, dbt_root = _init_repo_with_remote(tmp_path)
    _run_git(work, "remote", "add", "fork", "https://alice:pw123@github.com/alice/dbt.git")

    # Create a real merge conflict in models/orders.sql.
    rel_orders = (dbt_root / "models/orders.sql").relative_to(work).as_posix()
    _run_git(work, "checkout", "-b", "conflict-b")
    put(dbt_root, "models/orders.sql", "select 2 as id\n")
    _run_git(work, "add", rel_orders)
    _run_git(work, "commit", "-m", "branch b")
    _run_git(work, "checkout", "-")
    put(dbt_root, "models/orders.sql", "select 3 as id\n")
    _run_git(work, "add", rel_orders)
    _run_git(work, "commit", "-m", "branch main")
    proc = subprocess.run(["git", "merge", "conflict-b"], cwd=work, capture_output=True, text=True)
    assert proc.returncode != 0

    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=dbt_root))
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.press("alt+g")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, GitStatusScreen)
        await app.screen.workers.wait_for_complete()
        await pilot.pause()

        summary = str(app.screen.query_one("#git-summary", Static).content)
        assert "Conflicts" in summary
        assert app.screen._suggested_terminal_cmd == "git status"
        msg = str(app.screen.query_one("#dbt-message", Static).content)
        assert "conflict" in msg.lower()

        # Switch selected remote to `fork` and verify sanitized URL appears in #git-meta (without password).
        app.screen.query_one("#git-remote-select", Select).value = "fork"
        await pilot.pause()
        meta = str(app.screen.query_one("#git-meta", Static).content)
        assert "github.com/alice/dbt.git" in meta
        assert "pw123" not in meta
        await pilot.press("escape")


@pytest.mark.parametrize("mode", ["interactive", "non_interactive"])
@async_test
async def test_tui_task_unsaved_editor_edit_requires_renewed_trust_before_launch(tmp_path, mode):
    from datapug.command_runner import refresh_command_spec_trust

    root = project(tmp_path)
    makefile = put(root, "Makefile", "check:\n\techo v1\n")
    marker = tmp_path / f"launched_{mode}.log"
    launches: list[str] = []

    @contextmanager
    def fake_suspend():
        yield

    def fake_runner(spec: CommandSpec) -> int:
        launches.append(makefile.read_text(encoding="utf-8"))
        return 0

    if mode == "interactive":
        task = next(t for t in discover_project_tasks(root) if t.name == "make check")
        spec = CommandSpec(
            argv=task.argv,
            cwd=task.cwd,
            mode="interactive",
            label=task.name,
            project_defined=True,
            trust_fingerprint=task.trust_fingerprint,
            source_file=task.source_file,
        )
    else:
        script = (
            f"import pathlib\n"
            f"p = pathlib.Path({str(marker)!r})\n"
            f"prev = p.read_text(encoding='utf-8') if p.exists() else ''\n"
            f"p.write_text(prev + 'ran\\n', encoding='utf-8')\n"
        )
        spec = refresh_command_spec_trust(CommandSpec(
            argv=(sys.executable, "-c", script),
            cwd=root,
            mode="non_interactive",
            label="streamed check",
            project_defined=True,
            source_file="Makefile",
        ))

    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    async with app.run_test(size=(130, 44)) as pilot:
        # 1. Approve task for workspace and execute once.
        app.execute_command_spec(spec, suspend_factory=fake_suspend, interactive_runner=fake_runner)
        await pilot.pause()
        assert isinstance(app.screen, TaskTrustScreen)
        assert await pilot.click("#task-trust-workspace")
        async with asyncio.timeout(10):
            while app.runs.busy:
                await pilot.pause(0.02)
        await pilot.pause()
        if mode == "interactive":
            assert len(launches) == 1
        else:
            assert marker.read_text(encoding="utf-8").splitlines() == ["ran"]
        run_id = app.runs.records[0].id

        # 2. Modify Makefile in the editor WITHOUT saving to disk yet.
        app.open_dbt_file(str(root), "Makefile")
        await app.workers.wait_for_complete()
        await pilot.pause()
        modified = "check:\n\techo edited_before_autosave\n"
        app.editor.load_text(modified)
        assert makefile.read_text(encoding="utf-8") == "check:\n\techo v1\n"

        # 3. Immediately rerun before autosave -> must flush edit first and demand renewed trust BEFORE launch.
        app.runs.rerun(run_id)
        await pilot.pause()
        assert isinstance(app.screen, TaskTrustScreen)
        assert makefile.read_text(encoding="utf-8") == modified
        assert not app.runs.busy
        if mode == "interactive":
            assert len(launches) == 1
        else:
            assert marker.read_text(encoding="utf-8").splitlines() == ["ran"]

        # 4. Cancelling trust keeps launch count unchanged; approving once runs the updated task.
        assert await pilot.click("#task-trust-cancel")
        await pilot.pause()
        if mode == "interactive":
            assert len(launches) == 1
        else:
            assert marker.read_text(encoding="utf-8").splitlines() == ["ran"]

        app.runs.rerun(run_id)
        await pilot.pause()
        assert isinstance(app.screen, TaskTrustScreen)
        assert await pilot.click("#task-trust-once")
        async with asyncio.timeout(10):
            while app.runs.busy:
                await pilot.pause(0.02)
        await pilot.pause()
        if mode == "interactive":
            assert len(launches) == 2 and launches[-1] == modified
        else:
            assert marker.read_text(encoding="utf-8").splitlines() == ["ran", "ran"]


@async_test
async def test_tui_cancelled_and_timed_out_commands_reconcile_partial_file_edits(tmp_path):
    root = project(tmp_path)
    orders = put(root, "models/orders.sql", "select 1 as id\n")
    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))

    async with app.run_test(size=(130, 44)) as pilot:
        app.open_dbt_file(str(root), "models/orders.sql")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.editor.text == "select 1 as id\n"

        # 1. Cancelled streaming command mutates file before cancellation -> clean buffer must reconcile.
        cancel_script = (
            f"import pathlib, time\n"
            f"pathlib.Path({str(orders)!r}).write_text('select 201 as id\\n', encoding='utf-8', newline='\\n')\n"
            f"print('WRITTEN_CANCEL', flush=True)\n"
            f"time.sleep(30)\n"
        )
        app.execute_command_spec(CommandSpec(
            argv=(sys.executable, "-c", cancel_script),
            cwd=root,
            mode="non_interactive",
            label="cancel-writer",
        ))
        async with asyncio.timeout(10):
            while not (app.runs.records and any("WRITTEN_CANCEL" in m for m in app.runs.records[0].messages)):
                await pilot.pause(0.02)
        app.runs.cancel()
        async with asyncio.timeout(10):
            while app.runs.busy:
                await pilot.pause(0.02)
        await pilot.pause()
        assert app.runs.records[0].status == "cancelled"
        assert app.editor.text == "select 201 as id\n"

        # 2. Timed-out streaming command mutates file before timeout -> clean buffer must reconcile.
        timeout_script = (
            f"import pathlib, time\n"
            f"pathlib.Path({str(orders)!r}).write_text('select 302 as id\\n', encoding='utf-8', newline='\\n')\n"
            f"print('WRITTEN_TIMEOUT', flush=True)\n"
            f"time.sleep(30)\n"
        )
        app.execute_command_spec(CommandSpec(
            argv=(sys.executable, "-c", timeout_script),
            cwd=root,
            mode="non_interactive",
            label="timeout-writer",
            timeout_seconds=0.8,
        ))
        async with asyncio.timeout(10):
            while app.runs.busy:
                await pilot.pause(0.05)
        await pilot.pause()
        assert app.runs.records[0].status == "failed"
        assert any("timed out" in m.lower() for m in app.runs.records[0].messages)
        assert app.editor.text == "select 302 as id\n"

        # 3. Dirty buffer is preserved (never overwritten) when a timed-out command mutates disk.
        app.editor.load_text("select 999 as dirty_draft\n")
        dirty_script = (
            f"import pathlib, time\n"
            f"pathlib.Path({str(orders)!r}).write_text('select 404 as id\\n', encoding='utf-8', newline='\\n')\n"
            f"time.sleep(30)\n"
        )
        # Prevent pre-launch autosave from saving dirty_draft by marking disk revision stale.
        app._dbt_file["revision"] = "0" * 64
        app.execute_command_spec(CommandSpec(
            argv=(sys.executable, "-c", dirty_script),
            cwd=root,
            mode="non_interactive",
            label="dirty-timeout-writer",
            timeout_seconds=0.8,
        ))
        async with asyncio.timeout(10):
            while app.runs.busy:
                await pilot.pause(0.05)
        await pilot.pause()
        assert orders.read_text(encoding="utf-8") == "select 404 as id\n"
        assert app.editor.text == "select 999 as dirty_draft\n"

        # 4. Source/workspace guard: cancelling after switching workspace must NOT reconcile into the new scope.
        reconciled_after_switch: list[object] = []
        guard_script = (
            f"import pathlib, time\n"
            f"pathlib.Path({str(orders)!r}).write_text('select 505 as id\\n', encoding='utf-8', newline='\\n')\n"
            f"print('WRITTEN_GUARD', flush=True)\n"
            f"time.sleep(30)\n"
        )
        app.runs.start_command(
            CommandSpec(argv=(sys.executable, "-c", guard_script), cwd=root, mode="non_interactive", label="guard-writer"),
            trusted=True,
            on_reconcile=reconciled_after_switch.append,
        )
        async with asyncio.timeout(10):
            while not (app.runs.records and any("WRITTEN_GUARD" in m for m in app.runs.records[0].messages)):
                await pilot.pause(0.02)
        from datapug.engine import DataSource

        app.session.sources[app.session.active_id] = DataSource(
            app.session.active_id, "Replaced", "", "disconnected", "postgres"
        )
        app.runs.cancel()
        async with asyncio.timeout(10):
            while app.runs.busy:
                await pilot.pause(0.02)
        await pilot.pause()
        assert not reconciled_after_switch


@async_test
async def test_tui_timed_out_git_commit_hook_reconciles_clean_buffer(tmp_path, monkeypatch):
    from datapug import git as dbt_git
    from datapug.tui.git_status import GitStatusScreen

    _, work, dbt_root = _init_repo_with_remote(tmp_path)
    orders = put(dbt_root, "models/orders.sql", "select 10 as staged\n")
    rel_orders = orders.relative_to(work).as_posix()
    _run_git(work, "add", rel_orders)

    # Pre-commit hook reformats orders.sql, then hangs past the Git timeout.
    hook = work / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        f"#!/bin/sh\n"
        f"printf 'select 777 as hook_formatted\\n' > '{rel_orders}'\n"
        f"sleep 30\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)

    orig_init = dbt_git._UserGit.__init__

    def fast_timeout_init(self, executable: str, *, timeout: float = 45.0) -> None:
        orig_init(self, executable, timeout=min(timeout, 0.8))

    monkeypatch.setattr(dbt_git._UserGit, "__init__", fast_timeout_init)

    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=dbt_root))
    async with app.run_test(size=(130, 44)) as pilot:
        app.open_dbt_file(str(dbt_root), "models/orders.sql")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.editor.text == "select 10 as staged\n"

        await pilot.press("alt+g")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, GitStatusScreen)
        await app.screen.workers.wait_for_complete()
        await pilot.pause()

        app.screen.query_one("#git-commit-message", Input).value = "trigger slow hook"
        assert await pilot.click("#git-commit")
        async with asyncio.timeout(15):
            while app.screen._busy:
                await pilot.pause(0.05)
        await app.screen.workers.wait_for_complete()
        await pilot.pause()

        msg = str(app.screen.query_one("#dbt-message", Static).content)
        assert "timed out" in msg.lower()
        assert orders.read_text(encoding="utf-8") == "select 777 as hook_formatted\n"
        assert app.editor.text == "select 777 as hook_formatted\n"
        await pilot.press("escape")

