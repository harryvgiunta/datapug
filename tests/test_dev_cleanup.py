"""Regression tests for dev-branch reliability, concurrency, and dbt cleanup fixes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import pytest

from datapug.dbt_files import DbtFile, DbtFiles
from datapug.dbt_impact import _MANIFEST, _RESULTS
from datapug.dbt_run import _preview
from datapug.dbt_selector import _downstream_closure_by_name
from datapug.diff_state import DiffStateManager
from datapug.engine.d1api import CloudflareD1
from datapug.engine.datasources import DataSource, EngineError
from datapug.engine.execute import _page_read_by_default, _pg_previewable
from datapug.engine.pg_definition import _format_definition
from datapug.lineage_diff import _load_manifest_json
from datapug.project_tools import CheckedFile, _sqlfmt_scope
from datapug.shadow_git import ShadowGitError, _is_binary_bytes, _safe_read_disk_bytes
from datapug.sql import lex_sql
from datapug.tui import session as session_mod
from datapug.tui.session import Session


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


def test_lineage_diff_loads_target_scoped_manifest(tmp_path):
    scoped = tmp_path / "target" / "dev"
    scoped.mkdir(parents=True)
    payload = {"metadata": {"project_name": "demo"}, "nodes": {"model.demo.a": {"name": "a"}}}
    (scoped / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")

    loaded_auto = _load_manifest_json(tmp_path, "name: demo\ntarget-path: target\n")
    assert loaded_auto == payload
    loaded_named = _load_manifest_json(tmp_path, "name: demo\ntarget-path: target\n", target_name="dev")
    assert loaded_named == payload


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
