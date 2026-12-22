"""Regression tests for dev-branch reliability, concurrency, and dbt cleanup fixes."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import pytest

from datapug_dbt.dbt import DbtError
from datapug_dbt import dbt_docs as dbt_docs_mod
from datapug_dbt.dbt_docs import DbtDocs
from datapug_dbt.dbt_files import DbtFile, DbtFiles
from datapug_dbt.dbt_impact import _MANIFEST, _RESULTS
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug_dbt.dbt_run import _preview
from datapug_dbt.dbt_selector import SelectorScope, _downstream_closure_by_name, generate_dbt_build_plan
from datapug.diff_state import DiffMode, DiffStateManager
from datapug.engine.d1api import CloudflareD1
from datapug.engine.datasources import DataSource, EngineError
from datapug.engine.execute import _page_read_by_default, _pg_previewable
from datapug.engine.pg_definition import _format_definition
from datapug_dbt.lineage_diff import _load_manifest_json, analyze_lineage_diff
from datapug_dbt.project_tools import CheckedFile, _sqlfmt_scope
from datapug.shadow_git import (
    FileDiff,
    ShadowGitError,
    _is_binary_bytes,
    _safe_read_disk_bytes,
    default_gitignore_text,
    initialize_git_repository,
)
from datapug.sql import lex_sql
from datapug import storage as storage_mod
from datapug.storage import _JSONStore
from datapug.tui import session as session_mod
from datapug.tui.session import Session
from datapug import update_check as update_check_mod


def test_session_register_closes_previous_outside_value_cache_lock(tmp_path, monkeypatch):
    sess = Session(data_dir=tmp_path)
    first = DataSource("src1", "First", "doc", "parquet", "duckdb", con=object(), connection_key="a.parquet")
    second = DataSource("src1", "Second", "doc", "parquet", "duckdb", con=object(), connection_key="b.parquet")
    sess.register(first, activate=False)

    lock_free_during_close: list[bool] = []

    def fake_close(source: DataSource) -> None:
        acquired = []

        def probe() -> None:
            got = sess._value_cache_lock.acquire(blocking=False)
            acquired.append(got)
            if got:
                sess._value_cache_lock.release()

        t = threading.Thread(target=probe)
        t.start()
        t.join()
        lock_free_during_close.append(acquired[0])

    monkeypatch.setattr(session_mod, "close_source", fake_close)
    sess.register(second, activate=False)
    assert lock_free_during_close == [True]


def test_pg_previewable_allows_benign_column_names_and_rejects_writes():
    class _NonVolatileCon:
        class _Cur:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def execute(self, *a): pass
            def fetchone(self): return (False,)
        def cursor(self): return self._Cur()

    def words_and_tokens(sql: str):
        tokens = [t for t in lex_sql(sql, dialect="postgres") if t.kind not in {"whitespace", "comment"}]
        words = [t.text.upper() for t in tokens if t.kind == "word"]
        return words, tokens

    con = _NonVolatileCon()
    for safe in (
        "SELECT id, lock, copy, reset, refresh, call, do, analyze FROM events",
        "SELECT substring(name FROM 1 FOR 3) FROM users",
    ):
        words, tokens = words_and_tokens(safe)
        assert _page_read_by_default(words) is True
        assert _pg_previewable(con, words, tokens) is True

    for unsafe in (
        "SELECT id INTO temp_tbl FROM events",
        "WITH c AS (DELETE FROM events RETURNING id) SELECT id FROM c",
        "SELECT id FROM events FOR UPDATE",
        "SELECT id FROM events FOR SHARE",
        "SELECT id FROM events FOR NO KEY UPDATE",
        "INSERT INTO events VALUES (1)",
    ):
        words, tokens = words_and_tokens(unsafe)
        assert _pg_previewable(con, words, tokens) is False


def test_pg_format_definition_handles_null_deparser_outputs():
    with pytest.raises(EngineError, match="unavailable"):
        _format_definition("view", (None,))
    with pytest.raises(EngineError, match="unavailable"):
        _format_definition("routine", (None,))
    text = _format_definition("table", (None, None, ["id integer", None], [None, "CONSTRAINT pk PRIMARY KEY (id)"]))
    assert "id integer" in text
    assert "CONSTRAINT pk PRIMARY KEY (id)" in text


def test_d1_schema_resolves_case_insensitive_implicit_fk_primary_keys():
    class StubD1(CloudflareD1):
        def raw(self, sql, operation, *, submitted=False):
            if "sqlite_schema" in sql:
                return ["name", "type"], [["ParentTable", "table"], ["child", "table"]], None
            if "table_xinfo('ParentTable')" in sql:
                return ["cid", "name", "type", "pk", "hidden"], [[0, "id", "INTEGER", 1, 0]], None
            if "table_xinfo('child')" in sql:
                return ["cid", "name", "type", "pk", "hidden"], [[0, "parent_id", "INTEGER", 0, 0]], None
            if "foreign_key_list('ParentTable')" in sql:
                return ["id", "seq", "table", "from", "to"], [], None
            if "foreign_key_list('child')" in sql:
                return ["id", "seq", "table", "from", "to"], [[0, 0, "parenttable", "parent_id", None]], None
            raise AssertionError(f"unexpected sql: {sql}")

    class Op:
        def remaining(self):
            return 10.0

    con = StubD1("a" * 32, "00000000-0000-0000-0000-000000000000", "tok", None)  # type: ignore[arg-type]
    datasets = con.schema(Op())
    fks = datasets['"child"']["foreign_keys"]
    assert len(fks) == 1
    assert fks[0].columns == ("parent_id",)
    assert fks[0].target_columns == ("id",)


def _write_validated_target_artifacts(
    workspace: Path,
    profiles_dir: Path,
    *,
    project_name: str,
    profile: str,
    target_name: str,
    manifest_extra: dict | None = None,
    invocation_id: str = "11111111-1111-4111-8111-111111111111",
) -> Path:
    scoped = workspace / "target" / target_name
    scoped.mkdir(parents=True, exist_ok=True)
    manifest = {
        "metadata": {
            "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json",
            "project_name": project_name,
            "adapter_type": "postgres",
            "invocation_id": invocation_id,
        },
        "nodes": {},
        "sources": {},
        "child_map": {},
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    results = {
        "metadata": {
            "dbt_schema_version": "https://schemas.getdbt.com/dbt/run-results/v6.json",
            "invocation_id": invocation_id,
        },
        "args": {
            "profile": profile,
            "target": target_name,
            "profiles_dir": str(profiles_dir),
        },
        "results": [],
    }
    manifest_path = scoped / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (scoped / "run_results.json").write_text(json.dumps(results), encoding="utf-8")
    return manifest_path


def test_lineage_diff_loads_active_target_manifest_not_newest(tmp_path):
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (project_dir / "dbt_project.yml").write_text(
        "name: demo\nprofile: demo_prof\ntarget-path: target\nmodel-paths: [models]\n",
        encoding="utf-8",
    )
    (profiles_dir / "profiles.yml").write_text(
        "demo_prof:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      type: postgres\n"
        "      host: 127.0.0.1\n"
        "      user: u\n"
        "      password: p\n"
        "      port: 5432\n"
        "      dbname: db\n"
        "      schema: dev_s\n"
        "    prod:\n"
        "      type: postgres\n"
        "      host: 127.0.0.1\n"
        "      user: u\n"
        "      password: p\n"
        "      port: 5432\n"
        "      dbname: db\n"
        "      schema: prod_s\n",
        encoding="utf-8",
    )

    dev_manifest = _write_validated_target_artifacts(
        project_dir,
        profiles_dir,
        project_name="demo",
        profile="demo_prof",
        target_name="dev",
        invocation_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        manifest_extra={
            "nodes": {
                "model.demo.a": {"resource_type": "model", "name": "a"},
                "model.demo.b": {"resource_type": "model", "name": "b"},
            },
            "child_map": {"model.demo.a": [], "model.demo.b": []},
        },
    )
    prod_manifest = _write_validated_target_artifacts(
        project_dir,
        profiles_dir,
        project_name="demo",
        profile="demo_prof",
        target_name="prod",
        invocation_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        manifest_extra={
            "nodes": {
                "model.demo.a": {"resource_type": "model", "name": "a"},
                "model.demo.b": {"resource_type": "model", "name": "b"},
            },
            # Prod falsely says b is downstream of a; dev does not.
            "child_map": {"model.demo.a": ["model.demo.b"], "model.demo.b": []},
        },
    )
    # Make prod manifest strictly newer than dev manifest.
    now = time.time()
    os.utime(dev_manifest, (now - 100, now - 100))
    os.utime(prod_manifest, (now + 100, now + 100))

    dev_settings = DbtTargetSettings(str(profiles_dir), "dev")
    prod_settings = DbtTargetSettings(str(profiles_dir), "prod")

    loaded_dev = _load_manifest_json(project_dir, target_settings=dev_settings)
    assert loaded_dev is not None
    assert loaded_dev["child_map"]["model.demo.a"] == []

    loaded_prod = _load_manifest_json(project_dir, target_settings=prod_settings)
    assert loaded_prod is not None
    assert loaded_prod["child_map"]["model.demo.a"] == ["model.demo.b"]

    # Without a target, never scan target subdirectories by mtime.
    assert _load_manifest_json(project_dir) is None

    # Build selector pruning respects the active target's graph (keeps both a+ and b+ on dev).
    models = project_dir / "models"
    models.mkdir()
    (models / "a.sql").write_text("select 1 as id\n", encoding="utf-8")
    (models / "b.sql").write_text("select 2 as id\n", encoding="utf-8")
    state = DiffStateManager(project_dir, cache_dir=tmp_path / "cache")
    state.refresh()  # Establish initial shadow baseline before modifying models.
    (models / "a.sql").write_text("select 10 as id\n", encoding="utf-8")
    (models / "b.sql").write_text("select 20 as id\n", encoding="utf-8")
    state.refresh()
    plan_dev = generate_dbt_build_plan(state, scope=SelectorScope.DOWNSTREAM, target_settings=dev_settings)
    assert set(plan_dev.selectors) == {"a+", "b+"}
    plan_prod = generate_dbt_build_plan(state, scope=SelectorScope.DOWNSTREAM, target_settings=prod_settings)
    assert plan_prod.selectors == ("a+",)

    # Corrupted invocation_id on prod fails validation rather than falling back to dev.
    (project_dir / "target" / "prod" / "run_results.json").write_text(
        json.dumps({"metadata": {"invocation_id": "mismatch"}, "args": {}}),
        encoding="utf-8",
    )
    assert _load_manifest_json(project_dir, target_settings=prod_settings) is None


def test_dbt_run_preview_accepts_nested_json_and_wide_rows():
    payload = json.dumps([
        {"id": 1, "tags": ["a", "b"], "meta": {"ok": True}, "text": "hi\x1b[31m"},
    ])
    rows = _preview(payload, limit=10)
    assert rows is not None and len(rows) == 1
    assert rows[0]["tags"] == '["a","b"]'
    assert rows[0]["meta"] == '{"ok":true}'
    assert "\\u001b" in rows[0]["text"]

    wide = json.dumps([{f"c{i}": i for i in range(300)}])
    wide_rows = _preview(wide, limit=10)
    assert wide_rows is not None and len(wide_rows[0]) == 300


def test_dbt_impact_schema_regex_supports_newer_versions_and_rejects_v99():
    assert _MANIFEST.fullmatch("https://schemas.getdbt.com/dbt/manifest/v12.json")
    assert _MANIFEST.fullmatch("https://schemas.getdbt.com/dbt/manifest/v13.json")
    assert not _MANIFEST.fullmatch("https://schemas.getdbt.com/dbt/manifest/v99.json")
    assert _RESULTS.fullmatch("https://schemas.getdbt.com/dbt/run-results/v6.json")
    assert _RESULTS.fullmatch("https://schemas.getdbt.com/dbt/run-results/v7.json")


def test_dbt_selector_seeded_downstream_closure():
    manifest = {
        "nodes": {
            "model.p.a": {"resource_type": "model", "name": "a"},
            "model.p.b": {"resource_type": "model", "name": "b"},
            "model.p.c": {"resource_type": "model", "name": "c"},
            "model.p.unrelated": {"resource_type": "model", "name": "unrelated"},
        },
        "sources": {},
        "child_map": {
            "model.p.a": ["model.p.b"],
            "model.p.b": ["model.p.c"],
            "model.p.unrelated": ["model.p.c"],
        },
    }
    model_down, _ = _downstream_closure_by_name(None, manifest, seeds=(("a", False),))
    assert model_down == {"a": {"b", "c"}}


def test_shadow_git_binary_detection_and_disk_guards(tmp_path):
    # Latin-1 / Windows-1252 CSV content without NUL bytes is text, not binary.
    assert not _is_binary_bytes("café,naïve\n".encode("latin-1"))
    assert _is_binary_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00IHDR")

    big = tmp_path / "big.txt"
    big.write_bytes(b"a" * 32)
    assert _safe_read_disk_bytes(big, limit=32) == b"a" * 32
    with pytest.raises(ShadowGitError, match="size limit"):
        _safe_read_disk_bytes(big, limit=16)

    state = DiffStateManager(tmp_path, cache_dir=tmp_path / "cache")
    assert hasattr(state, "_lock")


def test_sqlfmt_scope_respects_sqlite_dialect(tmp_path):
    (tmp_path / "dbt_project.yml").write_text("name: demo\nmodel-paths: [models]\n", encoding="utf-8")
    models = tmp_path / "models"
    models.mkdir()
    sql = "SELECT `id` FROM `orders`"
    model_file = models / "m.sql"
    model_file.write_text(sql, encoding="utf-8")
    project = DbtFiles(tmp_path)
    entry = CheckedFile("models/m.sql", DbtFile(sql, "rev", False))
    assert _sqlfmt_scope(project, entry, "sqlite") is True


def test_storage_windows_retry_revalidates_external_update(tmp_path, monkeypatch):
    store = _JSONStore(tmp_path, "meta", {"v": "initial"}, lambda d: dict(d))
    store._save({"v": "first"})
    store_ok = _JSONStore(tmp_path / "ok", "meta", {"v": "initial"}, lambda d: dict(d))
    store_ok._save({"v": "before"})

    external_bytes = (json.dumps({"v": "external"}, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    real_replace = os.replace
    calls = 0

    def racing_replace(src, dst):
        nonlocal calls
        calls += 1
        if calls == 1:
            # Another process updates the destination while holding the sharing lock.
            store.path.write_bytes(external_bytes)
            raise PermissionError("sharing violation")
        return real_replace(src, dst)

    monkeypatch.setattr(storage_mod, "_WINDOWS_REPLACE_RETRY", True)
    monkeypatch.setattr(os, "replace", racing_replace)

    with pytest.raises(ValueError, match="changed outside this session"):
        store._save({"v": "mine"})
    assert calls == 1
    assert store.path.read_bytes() == external_bytes

    # A transient PermissionError without destination changes still retries and succeeds.
    transient_calls = 0

    def transient_replace(src, dst):
        nonlocal transient_calls
        transient_calls += 1
        if transient_calls == 1:
            raise PermissionError("transient lock")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", transient_replace)
    store_ok._save({"v": "after"})
    assert transient_calls == 2
    assert json.loads(store_ok.path.read_text(encoding="utf-8"))["v"] == "after"


def test_shadow_git_non_utf8_committed_blob_returns_none(tmp_path):
    git = shutil.which("git")
    if not git:
        pytest.skip("git required")
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run([git, "init", "-q"], cwd=repo, env=env, check=True)
    (repo / "dbt_project.yml").write_text("name: demo\nmodel-paths: [models]\n", encoding="utf-8")
    models = repo / "models"
    models.mkdir()
    latin1_bytes = "select 'café' as label\n".encode("latin-1")
    assert not _is_binary_bytes(latin1_bytes)
    (models / "legacy.sql").write_bytes(latin1_bytes)
    subprocess.run([git, "add", "."], cwd=repo, env=env, check=True)
    subprocess.run([git, "commit", "-qm", "latin1"], cwd=repo, env=env, check=True)

    # Convert working copy to UTF-8 while HEAD still holds Latin-1 bytes.
    (models / "legacy.sql").write_text("select 'café' as label\n", encoding="utf-8")

    state = DiffStateManager(repo, cache_dir=tmp_path / "cache")
    assert state.shadow.show_ref_file("HEAD", "models/legacy.sql") is None
    state.refresh()
    report = analyze_lineage_diff(state)
    assert "models/legacy.sql" in report.file_diffs


def _exercise_nonblocking_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    wait_timeout: float = 5.0,
) -> None:
    repo = tmp_path / "ws"
    repo.mkdir(exist_ok=True)
    (repo / "a.sql").write_text("select 1\n", encoding="utf-8")
    state = DiffStateManager(repo, cache_dir=tmp_path / "cache")

    entered = threading.Event()
    release = threading.Event()
    stale_diff = FileDiff(path="a.sql", old_path="a.sql", status="modified", hunks=(), binary=False)

    def slow_diff(*, drafts=None, base_commit=None):
        entered.set()
        assert release.wait(wait_timeout), "background refresh timed out waiting for UI thread"
        return [stale_diff]

    monkeypatch.setattr(state.shadow, "diff_working_tree_with_drafts", slow_diff)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(state.refresh)
        assert entered.wait(5.0)
        try:
            # UI-side draft update and getters must not block while background Git refresh runs.
            live = state.update_live_draft("a.sql", "select 3\n", "select 1\n")
            assert live is not None and live.hunks
            assert state.file_diff("a.sql") == live
            assert state.is_editable("a.sql") is True
            assert state.mode_badge()
            assert not future.done(), "background refresh exited before UI thread released it"
        finally:
            release.set()
        future.result(timeout=5.0)
    # Stale refresh must not overwrite the newer live draft diff.
    assert state.file_diff("a.sql") == live


def test_diff_state_refresh_does_not_block_live_draft_or_clobber_newer_edit(tmp_path, monkeypatch):
    _exercise_nonblocking_refresh(tmp_path, monkeypatch, wait_timeout=5.0)


def test_finish_ai_turn_preserves_review_ownership_if_first_diff_fails(tmp_path, monkeypatch):
    repo = tmp_path / "ws"
    repo.mkdir()
    (repo / "a.sql").write_text("select 1\n", encoding="utf-8")
    state = DiffStateManager(repo, cache_dir=tmp_path / "cache")
    state.refresh()

    state.begin_ai_turn(["a.sql"], prompt="edit a")
    (repo / "a.sql").write_text("select 2\n", encoding="utf-8")

    real_diff_ai = state.shadow.diff_ai_review
    calls = 0

    def flaky_diff_ai():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ShadowGitError("transient ai diff failure")
        return real_diff_ai()

    monkeypatch.setattr(state.shadow, "diff_ai_review", flaky_diff_ai)

    with pytest.raises(ShadowGitError, match="transient ai diff failure"):
        state.finish_ai_turn(["a.sql"])

    # Ownership and pending tracking must survive the failed first diff read (while remaining unlocked).
    assert state.mode == DiffMode.AI_REVIEW
    assert state.is_locked("a.sql") is False
    assert "a.sql" in state.locked_ai_paths()

    # Subsequent refresh recovers the pending AI review diffs cleanly.
    recovered = state.refresh()
    assert state.mode == DiffMode.AI_REVIEW
    assert "a.sql" in recovered
    assert state.is_locked("a.sql") is False
    assert "a.sql" in state.locked_ai_paths()


def test_git_diff_refresh_reconciles_cross_session_ai_review_locks(tmp_path):
    git = shutil.which("git")
    if not git:
        pytest.skip("git required")
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run([git, "init", "-q"], cwd=repo, env=env, check=True)
    (repo / "a.sql").write_text("select 1\n", encoding="utf-8")
    subprocess.run([git, "add", "."], cwd=repo, env=env, check=True)
    subprocess.run([git, "commit", "-qm", "init"], cwd=repo, env=env, check=True)

    cache = tmp_path / "cache"
    session_a = DiffStateManager(repo, cache_dir=cache)
    session_b = DiffStateManager(repo, cache_dir=cache)
    session_a.refresh()
    session_b.refresh()
    assert session_b.is_locked("a.sql") is False

    # Session A starts and finishes an AI edit, creating shared refs/ide/ai-base.
    session_a.begin_ai_turn(["a.sql"], prompt="session a edit")
    (repo / "a.sql").write_text("select 2\n", encoding="utf-8")
    session_a.finish_ai_turn(["a.sql"])

    # Session B's background refresh reconciles shared AI review paths while staying unlocked in GIT_DIFF.
    session_b.refresh()
    assert session_b.is_locked("a.sql") is False
    assert "a.sql" in session_b.locked_ai_paths()

    # Once Session A accepts all, Session B's next refresh clears the shared lock.
    session_a.accept_all()
    session_b.refresh()
    assert session_b.is_locked("a.sql") is False
    assert session_b.locked_ai_paths() == frozenset()


def test_live_draft_edit_preserves_unrelated_paths_from_concurrent_refresh(tmp_path, monkeypatch):
    repo = tmp_path / "ws"
    repo.mkdir()
    (repo / "a.sql").write_text("select 1\n", encoding="utf-8")
    (repo / "b.sql").write_text("select 10\n", encoding="utf-8")
    state = DiffStateManager(repo, cache_dir=tmp_path / "cache")
    state.refresh()

    # Unrelated file b.sql changes on disk while a.sql will receive live draft edits.
    (repo / "b.sql").write_text("select 20\n", encoding="utf-8")
    real_diff = state.shadow.diff_working_tree_with_drafts
    entered = threading.Event()
    release = threading.Event()

    def slow_scan(*, drafts=None, base_commit=None):
        entered.set()
        assert release.wait(5.0)
        return real_diff(drafts=drafts, base_commit=base_commit)

    monkeypatch.setattr(state.shadow, "diff_working_tree_with_drafts", slow_scan)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(state.refresh, drafts={"a.sql": "select 2\n"})
        assert entered.wait(5.0)
        live_a = state.update_live_draft("a.sql", "select 3\n", "select 1\n")
        assert live_a is not None
        release.set()
        merged = future.result(timeout=5.0)

    # Fresher live draft for a.sql is preserved AND newly discovered b.sql is published.
    assert state.file_diff("a.sql") == live_a
    assert state.file_diff("b.sql") is not None
    assert "b.sql" in merged

    # Reverting a.sql back to clean during a concurrent scan also preserves b.sql without resurrecting a.sql.
    entered.clear()
    release.clear()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(state.refresh, drafts={"a.sql": "select 2\n"})
        assert entered.wait(5.0)
        assert state.update_live_draft("a.sql", "select 1\n", "select 1\n") is None
        release.set()
        merged_clean = future.result(timeout=5.0)

    assert state.file_diff("a.sql") is None
    assert "a.sql" not in merged_clean
    assert state.file_diff("b.sql") is not None
    assert "b.sql" in merged_clean


def test_accept_and_revert_release_locks_even_if_followup_diff_fails(tmp_path, monkeypatch):
    def _make_ai_state(sub: str, files: dict[str, tuple[str, str]]) -> DiffStateManager:
        ws = tmp_path / sub
        ws.mkdir()
        for name, (before, _) in files.items():
            (ws / name).write_text(before, encoding="utf-8")
        mgr = DiffStateManager(ws, cache_dir=tmp_path / f"cache_{sub}")
        mgr.refresh()
        mgr.begin_ai_turn(list(files.keys()), prompt="ai edit")
        for name, (_, after) in files.items():
            (ws / name).write_text(after, encoding="utf-8")
        mgr.finish_ai_turn(list(files.keys()))
        assert mgr.mode == DiffMode.AI_REVIEW
        return mgr

    # 1. accept_all returns completed unlocked transition even if loading GIT_DIFF fails.
    mgr_accept = _make_ai_state("accept_all", {"a.sql": ("select 1\n", "select 2\n")})
    monkeypatch.setattr(
        mgr_accept.shadow,
        "diff_working_tree_with_drafts",
        lambda *, drafts=None, base_commit=None: (_ for _ in ()).throw(ShadowGitError("diff output limit")),
    )
    tr_accept = mgr_accept.accept_all()
    assert tr_accept.unlocked is True and tr_accept.transitioned_to_git_diff is True
    assert "diff output limit" in tr_accept.overlay_error
    assert mgr_accept.mode == DiffMode.GIT_DIFF
    assert mgr_accept.locked_ai_paths() == frozenset()
    assert mgr_accept.is_locked("a.sql") is False

    # 2. revert_all returns completed unlocked transition & reloaded_paths even if loading GIT_DIFF fails.
    mgr_revert = _make_ai_state("revert_all", {"a.sql": ("select 1\n", "select 2\n")})
    monkeypatch.setattr(
        mgr_revert.shadow,
        "diff_working_tree_with_drafts",
        lambda *, drafts=None, base_commit=None: (_ for _ in ()).throw(ShadowGitError("diff output limit")),
    )
    tr_revert = mgr_revert.revert_all()
    assert tr_revert.unlocked is True and tr_revert.reloaded_paths == ("a.sql",)
    assert "diff output limit" in tr_revert.overlay_error
    assert mgr_revert.mode == DiffMode.GIT_DIFF
    assert mgr_revert.locked_ai_paths() == frozenset()
    assert mgr_revert.is_locked("a.sql") is False

    # 3. Final single-file accept_file returns completed transition even if GIT_DIFF loading fails.
    mgr_final = _make_ai_state("accept_final", {"a.sql": ("select 1\n", "select 2\n")})
    monkeypatch.setattr(
        mgr_final.shadow,
        "diff_working_tree_with_drafts",
        lambda *, drafts=None, base_commit=None: (_ for _ in ()).throw(ShadowGitError("diff output limit")),
    )
    tr_final = mgr_final.accept_file("a.sql")
    assert tr_final.unlocked is True and tr_final.transitioned_to_git_diff is True
    assert "diff output limit" in tr_final.overlay_error
    assert mgr_final.mode == DiffMode.GIT_DIFF
    assert mgr_final.locked_ai_paths() == frozenset()
    assert mgr_final.is_locked("a.sql") is False

    # 4. Partial accept_file unlocks the accepted file while keeping the remaining file locked.
    mgr_partial = _make_ai_state(
        "accept_partial",
        {"a.sql": ("select 1\n", "select 2\n"), "b.sql": ("select 10\n", "select 20\n")},
    )
    monkeypatch.setattr(
        mgr_partial.shadow,
        "diff_ai_review",
        lambda: (_ for _ in ()).throw(ShadowGitError("transient ai diff failure")),
    )
    tr_partial = mgr_partial.accept_file("a.sql")
    assert tr_partial.unlocked is True and tr_partial.mode == DiffMode.AI_REVIEW
    assert "transient ai diff failure" in tr_partial.overlay_error
    assert mgr_partial.mode == DiffMode.AI_REVIEW
    assert mgr_partial.is_locked("a.sql") is False
    assert mgr_partial.is_locked("b.sql") is False
    assert mgr_partial.locked_ai_paths() == frozenset({"b.sql"})


def test_nonblocking_refresh_test_fails_when_lock_is_held(tmp_path, monkeypatch):
    """Meta-regression for Finding #5: restoring the coarse refresh lock must fail the nonblocking check."""
    real_refresh = DiffStateManager.refresh

    def blocking_refresh(self, *, drafts=None):
        with self._lock:
            return real_refresh(self, drafts=drafts)

    monkeypatch.setattr(DiffStateManager, "refresh", blocking_refresh)
    with pytest.raises(AssertionError):
        _exercise_nonblocking_refresh(tmp_path, monkeypatch, wait_timeout=0.15)


def test_dbt_docs_ownership_during_discovery_and_staging_cancellation(tmp_path, monkeypatch):
    (tmp_path / "dbt_project.yml").write_text("name: demo\n", encoding="utf-8")
    project = DbtFiles(tmp_path)

    async def exercise_discovery_cancel():
        docs = DbtDocs()
        entered = threading.Event()
        release = threading.Event()
        generate_called = False

        def slow_assets(proj):
            entered.set()
            assert release.wait(5.0)
            return ()

        async def fake_generate(self, args, root):
            nonlocal generate_called
            generate_called = True

        monkeypatch.setattr(dbt_docs_mod, "_assets", slow_assets)
        monkeypatch.setattr(DbtDocs, "_generate", fake_generate)

        start_task = asyncio.create_task(docs.start(project, 8123))
        await asyncio.to_thread(entered.wait, 5.0)
        assert docs._task is start_task

        with pytest.raises(DbtError, match="Stop the current documentation server"):
            await docs.start(project, 8124)

        stop_task = asyncio.create_task(docs.stop())
        await asyncio.sleep(0.02)
        assert not stop_task.done()

        release.set()
        await asyncio.wait_for(stop_task, 5.0)
        assert start_task.cancelled()
        assert docs._task is None
        assert generate_called is False

    asyncio.run(exercise_discovery_cancel())

    async def exercise_staging_cancel_waits_for_worker():
        docs = DbtDocs()
        entered = threading.Event()
        release = threading.Event()
        workspace_existed_after_wait: list[bool] = []
        created_dirs: list[Path] = []
        real_copyfile = shutil.copyfile

        monkeypatch.setattr(dbt_docs_mod, "_assets", lambda proj: ())

        async def fake_generate(self, args, root):
            target_idx = args.index("--target-path") + 1
            generated = Path(args[target_idx])
            generated.mkdir(parents=True, exist_ok=True)
            created_dirs.append(generated.parent)
            for name in ("index.html", "manifest.json", "catalog.json"):
                (generated / name).write_text("ok", encoding="utf-8")

        def slow_copyfile(src, dst):
            if not entered.is_set():
                entered.set()
                assert release.wait(5.0)
                workspace_existed_after_wait.append(Path(dst).parent.exists())
            return real_copyfile(src, dst)

        monkeypatch.setattr(DbtDocs, "_generate", fake_generate)
        monkeypatch.setattr(shutil, "copyfile", slow_copyfile)

        start_task = asyncio.create_task(docs.start(project, 8125))
        await asyncio.to_thread(entered.wait, 5.0)

        stop_task = asyncio.create_task(docs.stop())
        await asyncio.sleep(0.02)
        # Temp workspace must remain intact until the staging worker exits.
        assert created_dirs and created_dirs[0].exists()
        assert not stop_task.done()

        release.set()
        await asyncio.wait_for(stop_task, 5.0)
        assert start_task.cancelled()
        assert workspace_existed_after_wait == [True]
        assert not created_dirs[0].exists()
        assert docs._task is None

    asyncio.run(exercise_staging_cancel_waits_for_worker())

    async def exercise_cleanup_error_still_clears_task():
        docs = DbtDocs()
        monkeypatch.setattr(dbt_docs_mod, "_assets", lambda proj: ())

        async def fail_generate(self, args, root):
            raise DbtError("boom")

        monkeypatch.setattr(DbtDocs, "_generate", fail_generate)
        real_cleanup = tempfile.TemporaryDirectory.cleanup
        real_temp_dirs: list[tempfile.TemporaryDirectory[str]] = []

        def broken_cleanup(self):
            real_temp_dirs.append(self)
            raise PermissionError("locked by av")

        monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", broken_cleanup)
        try:
            with pytest.raises(PermissionError, match="locked by av"):
                await docs.start(project, 8126)
            assert docs._task is None
        finally:
            monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", real_cleanup)
            for td in real_temp_dirs:
                real_cleanup(td)

    asyncio.run(exercise_cleanup_error_still_clears_task())


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import _winapi
        import ctypes
        from ctypes.wintypes import DWORD, HANDLE

        try:
            handle = _winapi.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        except OSError:
            return False
        try:
            code = DWORD()
            api = ctypes.WinDLL("kernel32", use_last_error=True)
            api.GetExitCodeProcess.argtypes = (HANDLE, ctypes.POINTER(DWORD))
            if not api.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            _winapi.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def test_update_check_deadline_accounts_for_startup_and_reaps_process_tree(tmp_path, monkeypatch):
    now = time.monotonic()
    remaining_short = update_check_mod._worker_deadline(["s", "7.75", str(now + 2.0)]) - time.monotonic()
    assert 0.5 < remaining_short <= 2.1
    remaining_expired = update_check_mod._worker_deadline(["s", "7.75", str(now - 1.0)]) - time.monotonic()
    assert remaining_expired <= 0.05

    # Spawn a helper that spawns a long-lived grandchild process and writes its PID.
    pid_file = tmp_path / "grandchild.pid"
    helper = tmp_path / "spawner.py"
    helper.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(update_check_mod, "__file__", str(helper))
    monkeypatch.setattr(update_check_mod, "_SECONDS", 2.5)
    assert asyncio.run(update_check_mod.available_update()) is None

    assert pid_file.is_file(), "helper did not spawn grandchild before timeout"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 3.0
    while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _pid_alive(grandchild_pid)


def test_static_gitignore_is_robust_and_excludes_secrets_and_local_data(tmp_path):
    git = shutil.which("git")
    if not git:
        pytest.skip("git required")

    template = default_gitignore_text()
    for expected_pattern in (
        "target/",
        "dbt_packages/",
        "logs/",
        ".env",
        "!.env.example",
        "profiles.yml",
        "profiles.yaml",
        "*.duckdb",
        "*.sqlite3",
        "*.parquet",
        ".venv/",
        "__pycache__/",
        ".DS_Store",
    ):
        assert expected_pattern in template

    ws = tmp_path / "analytics"
    (ws / "models").mkdir(parents=True)
    (ws / "target").mkdir()
    (ws / "dbt_packages" / "pkg").mkdir(parents=True)
    (ws / "logs").mkdir()
    (ws / ".venv" / "bin").mkdir(parents=True)
    (ws / "__pycache__").mkdir()

    (ws / "dbt_project.yml").write_text("name: demo\nmodel-paths: [models]\n", encoding="utf-8")
    (ws / "models" / "stg_orders.sql").write_text("select 1 as id\n", encoding="utf-8")
    (ws / ".env.example").write_text("DB_HOST=localhost\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (ws / ".env.local").write_text("SECRET=2\n", encoding="utf-8")
    (ws / "profiles.yml").write_text("demo: {}\n", encoding="utf-8")
    (ws / "profiles.yaml").write_text("demo: {}\n", encoding="utf-8")
    (ws / "target" / "manifest.json").write_text("{}\n", encoding="utf-8")
    (ws / "dbt_packages" / "pkg" / "a.sql").write_text("select 1\n", encoding="utf-8")
    (ws / "logs" / "dbt.log").write_text("log\n", encoding="utf-8")
    (ws / "warehouse.duckdb").write_bytes(b"duck")
    (ws / "local.sqlite3").write_bytes(b"sqlite")
    (ws / "sample.parquet").write_bytes(b"PAR1")
    (ws / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    (ws / "__pycache__" / "mod.pyc").write_bytes(b"\x00")
    (ws / ".DS_Store").write_bytes(b"\x00")

    result = initialize_git_repository(ws, initial_branch="main", create_initial_commit=True, create_gitignore=True)
    assert result.created_gitignore is True
    assert result.initial_commit is not None
    assert (ws / ".gitignore").read_text(encoding="utf-8") == template

    tracked = set(
        subprocess.run([git, "ls-files"], cwd=ws, capture_output=True, text=True, check=True).stdout.splitlines()
    )
    assert {"dbt_project.yml", "models/stg_orders.sql", ".gitignore", ".env.example"} == tracked


def test_problems_missing_git_link_runs_git_init_gitignore_and_initial_commit(tmp_path):
    from textual.widgets import OptionList

    from datapug.tui.app import DataPugApp
    from datapug.tui.diff_view import InitGitScreen
    from datapug.tui.problems import ProblemsPanel
    from tests.test_dbt_analysis import feedback_ready
    from tests.test_problem_row_controls import click_cell, visible_lines

    git = shutil.which("git")
    if not git:
        pytest.skip("git required")

    home = tmp_path / "fresh_project"
    (home / "models").mkdir(parents=True)
    (home / "target").mkdir()
    (home / "dbt_project.yml").write_text("name: fresh\nmodel-paths: [models]\n", encoding="utf-8")
    (home / "models" / "stg_orders.sql").write_text("select 1 as id\n", encoding="utf-8")
    (home / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    (home / "target" / "manifest.json").write_text("{}\n", encoding="utf-8")
    (home / "local.parquet").write_bytes(b"PAR1")

    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path / "workspace", dbt_root=home))
        async with app.run_test(size=(145, 52)) as pilot:
            app.open_dbt_file(str(home), "models/stg_orders.sql")
            await feedback_ready(app, pilot)
            await pilot.pause(0.2)

            app.action_dbt_problems()
            await pilot.pause(0.1)
            listing = app.query_one("#dbt-problems-list", OptionList)
            prompts = [str(listing.get_option_at_index(i).prompt) for i in range(listing.option_count)]
            git_idx = next(i for i, p in enumerate(prompts) if "[Initialize Git]" in p)
            assert "No Git repository" in prompts[git_idx]

            # Clicking the row body (outside the link) opens the InitGitScreen dialog.
            lines = visible_lines(listing, git_idx)
            line, text = lines[0]
            await click_cell(pilot, listing, line, 2)
            await pilot.pause(0.1)
            assert isinstance(app.screen, InitGitScreen)
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, InitGitScreen)
            assert not (home / ".git").exists()

            # Clicking the [Initialize Git] link directly runs git init, writes static .gitignore, and commits.
            app.action_dbt_problems()
            await pilot.pause(0.1)
            link_line, link_text = next(
                (y, t) for y, t in visible_lines(listing, git_idx) if "[Initialize Git]" in t
            )
            await click_cell(pilot, listing, link_line, link_text.index("[Initialize Git]") + 2)
            await pilot.pause(0.3)
            await app.workers.wait_for_complete()
            await pilot.pause(0.3)

            assert (home / ".git").exists()
            assert (home / ".gitignore").read_text(encoding="utf-8") == default_gitignore_text()
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and mgr.is_real_git
            assert mgr.shadow.head_commit() is not None

            tracked = set(
                subprocess.run([git, "ls-files"], cwd=home, capture_output=True, text=True, check=True)
                .stdout.splitlines()
            )
            assert {"dbt_project.yml", "models/stg_orders.sql", ".gitignore"} == tracked

            # Missing Git problem disappears from the Problems list after initialization.
            panel = app.query_one(ProblemsPanel)
            assert all("[Initialize Git]" not in str(listing.get_option_at_index(i).prompt)
                       for i in range(listing.option_count))
            assert not any(getattr(row, "kind", "") == "init-git" for row in panel.rows)

    asyncio.run(scenario())


def test_no_git_toast_link_runs_git_init_gitignore_and_initial_commit(tmp_path):
    from textual.widgets._toast import Toast

    from datapug.tui.app import DataPugApp
    from tests.test_dbt_analysis import feedback_ready

    git = shutil.which("git")
    if not git:
        pytest.skip("git required")

    home = tmp_path / "toast_project"
    (home / "models").mkdir(parents=True)
    (home / "dbt_project.yml").write_text("name: toast_demo\nmodel-paths: [models]\n", encoding="utf-8")
    (home / "models" / "orders.sql").write_text("select 1 as id\n", encoding="utf-8")
    (home / ".env").write_text("SECRET=1\n", encoding="utf-8")

    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path / "workspace", dbt_root=home))
        async with app.run_test(size=(145, 52), notifications=True) as pilot:
            app.open_dbt_file(str(home), "models/orders.sql")
            await feedback_ready(app, pilot)
            await pilot.pause(0.2)

            toast = next(
                w for w in app.screen.query(Toast) if "Initialize Git" in w.render().plain
            )
            area = toast.content_region
            clicked = False
            for y in range(area.height):
                text = toast.render_line(y).text
                if "Initialize Git" in text:
                    col = text.index("Initialize Git") + 2
                    await pilot.click(toast, offset=(area.x - toast.region.x + col, area.y - toast.region.y + y))
                    clicked = True
                    break
            assert clicked
            await pilot.pause(0.3)
            await app.workers.wait_for_complete()
            await pilot.pause(0.3)

            assert (home / ".git").exists()
            assert (home / ".gitignore").read_text(encoding="utf-8") == default_gitignore_text()
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and mgr.is_real_git
            assert mgr.shadow.head_commit() is not None
            tracked = set(
                subprocess.run([git, "ls-files"], cwd=home, capture_output=True, text=True, check=True)
                .stdout.splitlines()
            )
            assert {"dbt_project.yml", "models/orders.sql", ".gitignore"} == tracked

    asyncio.run(scenario())


def test_tui_revert_and_accept_complete_when_overlay_diff_fails(tmp_path, monkeypatch):
    from datapug.tui.app import DataPugApp
    from tests.test_dbt_analysis import feedback_ready

    git = shutil.which("git")
    if not git:
        pytest.skip("git required")

    home = tmp_path / "tui_overlay_fail"
    (home / "models").mkdir(parents=True)
    (home / "dbt_project.yml").write_text("name: overlay_demo\nmodel-paths: [models]\n", encoding="utf-8")
    model = home / "models" / "orders.sql"
    model.write_text("select 1 as id\n", encoding="utf-8", newline="\n")

    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path / "workspace", dbt_root=home))
        async with app.run_test(size=(145, 52)) as pilot:
            app.open_dbt_file(str(home), "models/orders.sql")
            await feedback_ready(app, pilot)
            await pilot.pause(0.2)

            mgr = app.diff_controller.active_manager()
            assert mgr is not None
            mgr.refresh()

            # 1. Simulate OMP turn -> unlocked AI_REVIEW tracks pending file.
            before = app.diff_controller.begin_omp_turn(str(home))
            model.write_text("select 999 as ai_edit\n", encoding="utf-8", newline="\n")
            app.diff_controller.finish_omp_turn(
                str(home), before, turn_id="t1", chat_id="c1", chat_title="AI", turn_number=1,
                prompt="ai change", auto_apply=False,
            )
            await pilot.pause(0.1)
            assert mgr.mode == DiffMode.AI_REVIEW
            assert not app.editor.diff_lock_reason
            assert "models/orders.sql" in mgr.locked_ai_paths()

            # Inject overlay failure during post-revert GIT_DIFF loading.
            real_diff_wt = mgr.shadow.diff_working_tree_with_drafts
            monkeypatch.setattr(
                mgr.shadow,
                "diff_working_tree_with_drafts",
                lambda *, drafts=None, base_commit=None: (_ for _ in ()).throw(ShadowGitError("diff output limit")),
            )

            app.diff_controller.handle_bar_action("revert-all")
            await pilot.pause(0.1)
            assert model.read_text(encoding="utf-8") == "select 1 as id\n"
            assert app.editor.text == "select 1 as id\n"
            assert not app.editor.diff_lock_reason
            assert mgr.mode == DiffMode.GIT_DIFF
            assert not mgr.locked_ai_paths()

            # 2. Repeat for accept-all with the same overlay failure: review resolves cleanly.
            monkeypatch.setattr(mgr.shadow, "diff_working_tree_with_drafts", real_diff_wt)
            before2 = app.diff_controller.begin_omp_turn(str(home))
            model.write_text("select 888 as accepted\n", encoding="utf-8", newline="\n")
            app.diff_controller.finish_omp_turn(
                str(home), before2, turn_id="t2", chat_id="c1", chat_title="AI", turn_number=2,
                prompt="ai change 2", auto_apply=False,
            )
            await pilot.pause(0.1)
            assert mgr.mode == DiffMode.AI_REVIEW
            assert not app.editor.diff_lock_reason
            assert "models/orders.sql" in mgr.locked_ai_paths()

            monkeypatch.setattr(
                mgr.shadow,
                "diff_working_tree_with_drafts",
                lambda *, drafts=None, base_commit=None: (_ for _ in ()).throw(ShadowGitError("diff output limit")),
            )
            app.diff_controller.handle_bar_action("accept-all")
            await pilot.pause(0.1)
            assert app.editor.text == "select 888 as accepted\n"
            assert not app.editor.diff_lock_reason
            assert mgr.mode == DiffMode.GIT_DIFF
            assert not mgr.locked_ai_paths()

    asyncio.run(scenario())


def test_no_git_toast_link_rejects_after_switching_project_or_disabling_dbt(tmp_path):
    from textual.widgets._toast import Toast

    from datapug.tui.app import DataPugApp
    from tests.test_dbt_analysis import feedback_ready

    git = shutil.which("git")
    if not git:
        pytest.skip("git required")

    def _make_project(name: str) -> Path:
        root = tmp_path / name
        (root / "models").mkdir(parents=True)
        (root / "dbt_project.yml").write_text(f"name: {name}\nmodel-paths: [models]\n", encoding="utf-8")
        (root / "models" / "m.sql").write_text("select 1 as id\n", encoding="utf-8")
        return root

    proj_a = _make_project("proj_a")
    proj_b = _make_project("proj_b")
    proj_c = _make_project("proj_c")

    async def _click_toast_link(pilot, toast: Toast) -> None:
        area = toast.content_region
        for y in range(area.height):
            text = toast.render_line(y).text
            if "Initialize Git" in text:
                col = text.index("Initialize Git") + 2
                await pilot.click(toast, offset=(area.x - toast.region.x + col, area.y - toast.region.y + y))
                return
        raise AssertionError("Initialize Git link not found in toast")

    async def scenario_switch():
        app = DataPugApp(Session(data_dir=tmp_path / "ws_switch"))
        async with app.run_test(size=(145, 52), notifications=True) as pilot:
            assert app.set_dbt_enabled(True)
            assert app.set_dbt_project_dir(str(proj_a))
            app.open_dbt_file(str(proj_a), "models/m.sql")
            await feedback_ready(app, pilot)
            await pilot.pause(0.2)

            toast_a = next(w for w in app.screen.query(Toast) if "Initialize Git" in w.render().plain)
            # Switch to project B while project A's toast is still visible.
            assert app.set_dbt_project_dir(str(proj_b))
            app.open_dbt_file(str(proj_b), "models/m.sql")
            await pilot.pause(0.1)

            await _click_toast_link(pilot, toast_a)
            await pilot.pause(0.2)
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)

            assert not (proj_a / ".git").exists()
            assert not (proj_b / ".git").exists()

    asyncio.run(scenario_switch())

    async def scenario_disable():
        app = DataPugApp(Session(data_dir=tmp_path / "ws_disable"))
        async with app.run_test(size=(145, 52), notifications=True) as pilot:
            assert app.set_dbt_enabled(True)
            assert app.set_dbt_project_dir(str(proj_c))
            app.open_dbt_file(str(proj_c), "models/m.sql")
            await feedback_ready(app, pilot)
            await pilot.pause(0.2)

            toast_c = next(w for w in app.screen.query(Toast) if "Initialize Git" in w.render().plain)
            assert app.set_dbt_enabled(False)
            await pilot.pause(0.1)

            await _click_toast_link(pilot, toast_c)
            await pilot.pause(0.2)
            await app.workers.wait_for_complete()
            await pilot.pause(0.2)

            assert not (proj_c / ".git").exists()

    asyncio.run(scenario_disable())


def test_git_init_in_flight_blocks_ai_turn_start_and_preserves_clean_transition(tmp_path, monkeypatch):
    from datapug.tui import diff_view as diff_view_mod
    from datapug.tui.app import DataPugApp
    from tests.test_dbt_analysis import feedback_ready

    git = shutil.which("git")
    if not git:
        pytest.skip("git required")

    home = tmp_path / "init_race_project"
    (home / "models").mkdir(parents=True)
    (home / "dbt_project.yml").write_text("name: race_demo\nmodel-paths: [models]\n", encoding="utf-8")
    model = home / "models" / "orders.sql"
    model.write_text("select 1 as id\n", encoding="utf-8", newline="\n")

    entered = threading.Event()
    release = threading.Event()
    real_init = diff_view_mod.initialize_git_repository

    def blocking_init(workspace, **kwargs):
        entered.set()
        assert release.wait(5.0)
        return real_init(workspace, **kwargs)

    monkeypatch.setattr(diff_view_mod, "initialize_git_repository", blocking_init)

    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path / "workspace", dbt_root=home))
        async with app.run_test(size=(145, 52)) as pilot:
            app.open_dbt_file(str(home), "models/orders.sql")
            await feedback_ready(app, pilot)
            await pilot.pause(0.2)

            # Launch background Git initialization and wait until it is running.
            app.diff_controller.initialize_git_now(home)
            assert await asyncio.to_thread(entered.wait, 5.0)

            try:
                # Starting an AI turn while Git init is running must be refused cleanly.
                with pytest.raises(DbtError, match="Git initialization is in progress"):
                    app.diff_controller.begin_omp_turn(str(home))
                assert model.read_text(encoding="utf-8") == "select 1 as id\n"
                mgr = app.diff_controller.active_manager()
                assert mgr is not None and mgr.mode != DiffMode.AI_REVIEW
            finally:
                release.set()

            await pilot.pause(0.3)
            await app.workers.wait_for_complete()
            await pilot.pause(0.3)

            # Real Git repo initialized cleanly with original pre-AI content in HEAD.
            assert (home / ".git").exists()
            committed = subprocess.run(
                [git, "show", "HEAD:models/orders.sql"],
                cwd=home,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            assert committed == "select 1 as id\n"

            # After Git init finishes, an OMP turn records cleanly and enters unlocked AI_REVIEW when auto_apply=False.
            before = app.diff_controller.begin_omp_turn(str(home))
            assert before is not None
            model.write_text("select 2 as mid_init_ai\n", encoding="utf-8")
            app.diff_controller.finish_omp_turn(
                str(home), before, turn_id="t-after-init", chat_id="c1", chat_title="AI",
                turn_number=1, prompt="edit after init", auto_apply=False,
            )
            await pilot.pause(0.1)
            mgr = app.diff_controller.active_manager()
            assert mgr is not None and mgr.is_real_git and mgr.mode == DiffMode.AI_REVIEW
            assert model.read_text(encoding="utf-8") == "select 2 as mid_init_ai\n"
            assert not app.editor.diff_lock_reason
            assert "models/orders.sql" in mgr.locked_ai_paths()

    asyncio.run(scenario())
