"""Tests for Tier 1 confined overlay, PublicationJournal, Tier 2/3 sandbox, and HostToolBroker."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from datapug.ai.host_tools import HostToolBroker
from datapug.ai.overlay import OverlayError, PublicationJournal, WorkspaceOverlay, normalize_overlay_path
from datapug.ai.sandbox import (
    SandboxBackendInfo,
    SandboxLimits,
    SandboxRunner,
    build_container_run_args,
)
from datapug.engine import DataSource
from datapug.sql import ColumnDef


def _make_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "dbt_project.yml").write_text("name: demo\nversion: 1.0.0\n", encoding="utf-8")
    (root / "models").mkdir()
    (root / "models" / "orders.sql").write_text("select id, total from raw.orders\n", encoding="utf-8")
    (root / "seeds").mkdir()
    (root / "seeds" / "customers.csv").write_text("id,email\n1,alice@example.com\n2,bob@example.com\n", encoding="utf-8")
    (root / ".env").write_text("SECRET_TOKEN=supersecret\n", encoding="utf-8")
    (root / "profiles.yml").write_text("demo:\n  target: dev\n", encoding="utf-8")
    (root / ".dbtignore").write_text("models/secret_model.sql\n", encoding="utf-8")
    (root / "models" / "secret_model.sql").write_text("select 1\n", encoding="utf-8")
    return root


def test_overlay_confinement_and_draft_precedence(tmp_path: Path) -> None:
    proj = _make_project(tmp_path / "proj")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret", encoding="utf-8")

    # Reject traversal, absolute paths, URI schemes, secret files, ignored dirs
    for bad in (
        "../outside.txt",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "local://1.log",
        "file:///etc/passwd",
        ".env",
        ".env.local",
        "profiles.yml",
        ".git/config",
        ".omp/config.yml",
        "certs/server.key",
    ):
        with pytest.raises(OverlayError):
            normalize_overlay_path(bad)

    overlay = WorkspaceOverlay(
        project_root=proj,
        dbt_enabled=True,
        live_drafts={"models/orders.sql": "select id, total, status from raw.orders -- unsaved draft\n"},
        checkpoint_path=tmp_path / "checkpoints" / "c1.json",
    )
    # .dbtignore excluded
    with pytest.raises(OverlayError):
        overlay.read_file("models/secret_model.sql")

    # Live unsaved draft beats stale disk in read and search
    read_res = overlay.read_file("models/orders.sql")
    assert read_res["source"] == "draft"
    assert "-- unsaved draft" in read_res["content"]
    hits = overlay.search_files("unsaved draft")
    assert len(hits) == 1 and hits[0]["path"] == "models/orders.sql"

    # CSV is header-only by default
    csv_res = overlay.read_file("seeds/customers.csv")
    assert csv_res["header_only"] is True
    assert "id,email" in csv_res["content"]
    assert "alice@example.com" not in csv_res["content"]

    # Incremental 20-test staging with zero host writes & checkpoint recovery
    for i in range(20):
        overlay.write_file(f"tests/test_order_{i:02d}.sql", f"select * from {{{{ ref('orders') }}}} where id = -{i}\n", create_only=True)
    assert len(overlay.staged_paths()) == 20
    assert not (proj / "tests").exists()  # Host disk untouched!

    # Selective removal preserves 19/20 staged artifacts
    overlay.remove_staged("tests/test_order_03.sql")
    assert len(overlay.staged_paths()) == 19

    # Checkpoint survives restart cleanly
    restored = WorkspaceOverlay(project_root=proj, dbt_enabled=True, checkpoint_path=tmp_path / "checkpoints" / "c1.json")
    assert restored.load_checkpoint() is True
    assert len(restored.staged_paths()) == 19
    assert "tests/test_order_03.sql" not in restored.staged_files

    # A checkpoint may have been edited, or its project ignore rules may have changed.
    payload = json.loads(restored.checkpoint_path.read_bytes())
    for unsafe in ('../outside.txt', 'models/secret_model.sql', 'profiles.yml'):
        payload['staged_files'][-1]['path'] = unsafe
        restored.checkpoint_path.write_text(json.dumps(payload), encoding='utf-8')
        retry = WorkspaceOverlay(project_root=proj, dbt_enabled=True, checkpoint_path=restored.checkpoint_path)
        assert not retry.load_checkpoint() and not retry.staged_files

    # dbt_enabled=False blocks all project file operations
    disabled = WorkspaceOverlay(project_root=proj, dbt_enabled=False)
    with pytest.raises(OverlayError):
        disabled.list_files()
    with pytest.raises(OverlayError):
        disabled.read_file("models/orders.sql")


def test_publication_journal_capture_and_safe_rollback(tmp_path: Path) -> None:
    proj = _make_project(tmp_path / "proj")
    journal_dir = tmp_path / "journals"
    orig_orders = (proj / "models" / "orders.sql").read_text(encoding="utf-8")

    journal = PublicationJournal.capture(
        proj, ["models/orders.sql", "tests/new_test.sql"], journal_dir=journal_dir, prompt="add test"
    )
    # Simulate Apply writing both files
    (proj / "models" / "orders.sql").write_text("select id from raw.orders -- ai edit\n", encoding="utf-8")
    (proj / "tests").mkdir()
    (proj / "tests" / "new_test.sql").write_text("select 1 where false\n", encoding="utf-8")
    journal.record_post_write(["models/orders.sql", "tests/new_test.sql"])

    # Simulate user making a subsequent edit to orders.sql
    (proj / "models" / "orders.sql").write_text("select id from raw.orders -- user later edit\n", encoding="utf-8")

    # Rollback with preserve_later_edits=True deletes untouched new_test.sql but preserves user's orders.sql!
    report = journal.rollback(preserve_later_edits=True)
    assert not report.complete
    assert report.deleted == ("tests/new_test.sql",)
    assert report.skipped_modified == ("models/orders.sql",)
    assert not (proj / "tests" / "new_test.sql").exists()
    assert "-- user later edit" in (proj / "models" / "orders.sql").read_text(encoding="utf-8")

    # Explicit force rollback restores original bytes
    report2 = journal.rollback(["models/orders.sql"], preserve_later_edits=False)
    assert report2.complete
    assert (proj / "models" / "orders.sql").read_text(encoding="utf-8") == orig_orders


def test_sandbox_tiers_and_hardened_container_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proj = _make_project(tmp_path / "proj")
    overlay = WorkspaceOverlay(project_root=proj, dbt_enabled=True)

    # Tier 1 refuses shell commands
    t1 = SandboxRunner("overlay", overlay)
    with pytest.raises(OverlayError, match="Tier 1"):
        asyncio.run(t1.run_command("echo hi"))

    # Tier 2 with unavailable backend refuses silent host fallback
    unavailable = SandboxBackendInfo(available=False, error="No Docker")
    t2 = SandboxRunner("sandbox", overlay, backend=unavailable)
    with pytest.raises(OverlayError, match="never silently falls back"):
        asyncio.run(t2.run_command("echo hi"))

    # Hardened container arguments enforce confinement and never mount host project directly
    fake_docker = SandboxBackendInfo(available=True, backend="docker", executable="/usr/bin/docker", version="27.3")
    staging = tmp_path / "staging"
    staging.mkdir()
    argv = build_container_run_args(fake_docker, staging_dir=staging, command="pytest", limits=SandboxLimits())
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges" in argv
    assert "--read-only" in argv
    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert str(proj.resolve()) not in " ".join(argv)

    # Recreate refuses discarding unpublished overlay work unless forced
    overlay.write_file("tests/t1.sql", "select 1\n", create_only=True)
    with pytest.raises(OverlayError, match="Unpublished overlay changes"):
        t2.recreate(force=False)
    t2.recreate(force=True)

    # Tier 3 Trusted host scrubs provider secrets from child environment
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leak")
    monkeypatch.setenv("YOLO_AUTO_API_KEY", "yolo-must-not-leak")
    t3 = SandboxRunner("trusted_host", overlay, scrub_secrets=("custom-hdr-secret",))
    cmd = "if ($env:OPENAI_API_KEY -or $env:YOLO_AUTO_API_KEY) { exit 9 } else { Write-Output 'clean' }" if os.name == "nt" else "test -z \"$OPENAI_API_KEY$YOLO_AUTO_API_KEY\" && echo clean"
    outcome = asyncio.run(t3.run_command(cmd))
    assert outcome.exit_code == 0
    assert "clean" in outcome.stdout


def test_host_tool_broker_permissions_and_dbt_decoupling(tmp_path: Path) -> None:
    proj = _make_project(tmp_path / "proj")
    src = DataSource(
        "pg1", "PG", "", "disconnected", "postgres",
        datasets={"public.orders": {"rows": None, "columns": [ColumnDef("id", "integer")]}},
    )

    class _StubSession:
        def __init__(self) -> None:
            self.sources = {"pg1": src}
            self.ai_allow_schema_refreshes = False
            self.ai_allow_sample_data = False
            self.ai_test_queries = False
            self.ai_allow_query_execution = False
            self._hist_grant: int | None = None
            self.ai_config = type("Cfg", (), {"sample_rows": 5, "timeout": 30.0})()

        def chat_history_grant(self, key: str) -> int | None:
            return self._hist_grant

        def functions_for(self, sid: str) -> dict[str, Any]:
            return {}

        def history_for(self, key: str) -> list[Any]:
            return []

        def source_connected(self, sid: str) -> bool:
            return False

        def schema_cache_info(self, sid: str) -> str:
            return "offline cache"

    sess = _StubSession()
    overlay = WorkspaceOverlay(project_root=proj, dbt_enabled=True, current_sql="select 1;")
    sandbox = SandboxRunner("overlay", overlay)
    dbt_calls: list[tuple[str, str, str]] = []

    async def fake_dbt(cmd: str, sel: str, scope: str) -> dict[str, Any]:
        dbt_calls.append((cmd, sel, scope))
        return {"exit_code": 0, "status": "passed", "command": cmd}

    gen = {"ok": True}
    broker = HostToolBroker(
        session=sess,
        source=src,
        source_key="pg1",
        overlay=overlay,
        sandbox=sandbox,
        generation_check=lambda: gen["ok"],
        credentials=("sk-secret-value",),
        allow_file_tools=True,
        allow_db_tools=True,
        allow_dbt_tools=True,
        allow_shell_tool=True,
        dbt_runner=fake_dbt,
    )
    names = {s.name for s in broker.tool_specs()}
    # Tier 1 overlay never exposes run_command even if allow_shell_tool=True!
    assert "run_command" not in names
    # explain_query is hidden while ai_test_queries is False
    assert "explain_query" not in names
    assert "read_file" in names and "write_file" in names and "run_dbt" in names
    sess.ai_test_queries = True
    assert "explain_query" in {s.name for s in broker.tool_specs()}
    sess.ai_test_queries = False

    async def scenario() -> None:
        # Schema permission enforced
        r1 = await broker.execute("1", "inspect_schema", {})
        assert r1.is_error and "Share schema metadata" in r1.text

        # Enabling schema allows inspect_schema
        sess.ai_allow_schema_refreshes = True
        r2 = await broker.execute("2", "inspect_schema", {})
        assert not r2.is_error and "public.orders" in r2.text

        # run_dbt works independently of ai_test_queries / ai_allow_query_execution!
        r3 = await broker.execute("3", "run_dbt", {"command": "test", "selection": "orders"})
        assert not r3.is_error and dbt_calls == [("test", "orders", "selection")]

        # Credential in args blocked
        r4 = await broker.execute("4", "write_file", {"path": "models/a.sql", "content": "select 'sk-secret-value'"})
        assert r4.is_error

        # Revoked generation blocks further calls
        gen["ok"] = False
        r5 = await broker.execute("5", "list_files", {})
        assert r5.is_error and "revoked" in r5.text

    asyncio.run(scenario())
