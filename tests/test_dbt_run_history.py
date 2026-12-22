from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from threading import Barrier

import pytest

from datapug_dbt import run_history as history
from datapug_dbt.run_history import MAX_MESSAGES, MAX_NODES, RunHistory, RunNode, RunRecord


def run(number=1, *, workspace="saved-postgres:private-host", project="C:/private/root", **fields):
    return replace(RunRecord(f"r{number}", workspace, project, "Build & test", "analytics / dev", float(number),
                             "success", float(number + 1), 0, file="models/orders.sql"), **fields)


def load(store, record):
    return store.load(record.workspace, record.project)


def test_restart_isolates_workspaces_and_project_roots(tmp_path):
    record = run(2, status="failed", exit_code=1, messages=["dbt Core started.", "Project graph loaded.",
                 "dbt build failed · 2 node results. Check SQL syntax in the node and its macros."],
                 nodes={"test.shop.orders": RunNode("test.shop.orders", "fail",
                        "1 failure reported. Review the test definition and affected data.",
                        "models/tests.yml", 0, "b" * 64, rows_affected=0, execution_time=0.125)}, reported_rows=0)
    cancelled = run(4, status="cancelled", exit_code=None)
    other_project = run(2, project="C:/archive/root")
    other_workspace = run(2, workspace="duplicate workspace")
    store = RunHistory(tmp_path)
    for item in (cancelled, other_project, other_workspace, record):
        store.save(item)

    restarted = RunHistory(tmp_path)
    assert load(restarted, record) == [cancelled, record]
    assert load(restarted, other_project) == [other_project]
    assert load(restarted, other_workspace) == [other_workspace]
    assert restarted.load(other_workspace.workspace, other_project.project) == []
    contents = (tmp_path / "dbt-runs.json").read_text(encoding="utf-8")
    assert all(private not in contents for private in (record.workspace, "private-host", "private/root", "archive/root"))


def test_only_classified_display_fields_survive_restart(tmp_path):
    secret = "token=super-secret"
    node = RunNode("model.p.orders", "error", f"adapter exception: {secret}", "models/orders.sql", 0, secret)
    record = run(label=f"dbt build --vars {secret}", target=f"db://host:5432/{secret}",
                 messages=["dbt Core started.", "select private_column from secret_table", secret,
                           "Project graph loaded.\x1b[31m", "Processing node 1 of 3\u2026"],
                 nodes={node.unique_id: node, "invalid": RunNode("invalid", "success")})
    # A caller can attach rich session-only data; storage is an explicit projection, not asdict(record).
    record.evidence = {"query": "select private_column", "rows": [[secret]]}
    store = RunHistory(tmp_path)
    store.save(record)
    saved, = load(store, record)
    assert saved.label == "dbt run" and saved.target == ""
    assert saved.messages == ["dbt Core started.", "Processing node 1 of 3\u2026"]
    assert saved.nodes == {node.unique_id: replace(node, reason="", revision="")}
    text = (tmp_path / "dbt-runs.json").read_text(encoding="utf-8")
    assert all(s not in text for s in (secret, "secret_table", "private_column", "--vars", "db://", "evidence"))


@pytest.mark.parametrize("path", ["../secret.sql", "models/../secret.sql", "C:relative.sql", "C:/root/model.sql",
                                 "\\\\host\\share\\a.sql", "/private/a.sql", "models/aux.sql", "a.sql:other.sql",
                                 "models/a\nsecret.sql", "models/profiles.yml", "models/.git/a.sql"])
def test_invalid_paths_never_enable_navigation(tmp_path, path):
    node = RunNode("model.p.orders", "success", path=path, row=10, revision="a" * 64)
    record = run(nodes={node.unique_id: node}, file=path)
    store = RunHistory(tmp_path)
    store.save(record)
    saved, = load(store, record)
    assert saved.file == ""
    assert saved.nodes[node.unique_id] == RunNode(node.unique_id, node.status)


def test_missing_or_legacy_workspace_load_never_creates_history(tmp_path):
    absent = tmp_path / "absent"
    assert RunHistory(absent).load("ws", "p") == []
    assert not absent.exists()
    workspace = tmp_path / "workspace.json"
    workspace.write_bytes(b'{"version":1}')
    assert RunHistory(tmp_path).load("ws", "p") == []
    assert list(tmp_path.iterdir()) == [workspace]
    assert workspace.read_bytes() == b'{"version":1}'


def test_pre_metrics_history_loads_without_inventing_values_or_rewriting(tmp_path):
    store = RunHistory(tmp_path)
    node = RunNode("model.p.orders", "success", path="models/orders.sql")
    record = run(nodes={node.unique_id: node})
    store.save(record)
    path = tmp_path / "dbt-runs.json"
    doc = json.loads(path.read_bytes())
    entry, = doc["runs"]
    del entry["reported_rows"], entry["nodes"][0]["rows_affected"], entry["nodes"][0]["execution_time"]
    original = json.dumps(doc).encode()
    path.write_bytes(original)
    assert load(store, record) == [record] and path.read_bytes() == original
    store.save(run(2, reported_rows=8))
    assert load(store, record) == [run(2, reported_rows=8), record]


@pytest.mark.parametrize("payload", [b"{broken", b'{"version":0,"runs":[]}', b'{"version":1,"runs":{},"runs":[]}',
                                    b'{"version":1,"runs":[{"id":"invalid"}]}'])
def test_bad_documents_are_not_replaced_on_load_or_save(tmp_path, payload):
    path = tmp_path / "dbt-runs.json"
    path.write_bytes(payload)
    store = RunHistory(tmp_path)
    with pytest.raises(ValueError):
        load(store, run())
    with pytest.raises(ValueError):
        store.save(run())
    assert path.read_bytes() == payload


@pytest.mark.parametrize("changes", [{"status": "running"}, {"finished": None}, {"started": float("nan")},
                                    {"finished": float("inf")}, {"finished": 0}, {"exit_code": True}])
def test_invalid_finalization_cannot_displace_saved_result(tmp_path, changes):
    store = RunHistory(tmp_path)
    record = run()
    store.save(record)
    with pytest.raises(ValueError):
        store.save(replace(record, **changes))
    assert load(store, record) == [record]


@pytest.mark.parametrize("field,value", [("messages", ["select password from users"]), ("reported_rows", False),
                                         ("rows_affected", -1), ("execution_time", "secret")])
def test_tampered_display_data_is_never_shown_or_rewritten(tmp_path, field, value):
    store = RunHistory(tmp_path)
    node = RunNode("model.p.orders", "success")
    record = run(nodes={node.unique_id: node})
    store.save(record)
    path = tmp_path / "dbt-runs.json"
    doc = json.loads(path.read_bytes())
    entry = doc["runs"][0]
    (entry["nodes"][0] if field in {"execution_time", "rows_affected"} else entry)[field] = value
    tampered = json.dumps(doc).encode()
    path.write_bytes(tampered)
    with pytest.raises(ValueError):
        load(store, record)
    with pytest.raises(ValueError):
        store.save(run(2))
    assert path.read_bytes() == tampered


def test_retention_is_newest_first_per_scope_and_globally(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "MAX_RECORDS", 2)
    monkeypatch.setattr(history, "MAX_TOTAL_RECORDS", 3)
    store = RunHistory(tmp_path)
    other = run(1, workspace="other")
    recent_other = run(5, workspace="other")
    for record in (run(4), other, run(2), run(3), recent_other):
        store.save(record)
    assert load(store, run()) == [run(4), run(3)]
    assert load(store, other) == [recent_other]


@pytest.mark.parametrize("startup", [[], ["dbt Core started.", "Database adapter loaded.", "Project graph loaded."]])
def test_large_run_retains_startup_and_bounded_tail_of_progress(tmp_path, startup):
    nodes = {n.unique_id: n for n in (RunNode(f"model.p.m{i}", "success") for i in range(MAX_NODES + 3))}
    messages = [f"Processing node {i} of {MAX_MESSAGES + 3}\u2026" for i in range(1, MAX_MESSAGES + 4)]
    record = run(nodes=nodes, messages=startup + messages)
    store = RunHistory(tmp_path)
    store.save(record)
    saved, = load(store, record)
    assert list(saved.nodes) == list(nodes)[:MAX_NODES]
    assert saved.messages == startup + messages[-(MAX_MESSAGES - len(startup)):]


def test_interleaved_writers_merge_and_replacing_an_id_does_not_duplicate_it(tmp_path):
    first, second = RunHistory(tmp_path), RunHistory(tmp_path)
    first.save(run())
    assert load(second, run()) == [run()]
    together = Barrier(2)

    def finish(store, number):
        together.wait(timeout=5)
        store.save(run(number))

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(finish, first, 3), pool.submit(finish, second, 2)
        a.result(timeout=10)
        b.result(timeout=10)
    updated = run(2, status="failed", exit_code=1)
    second.save(updated)
    assert load(first, run()) == [run(3), updated, run()]


def test_failed_atomic_replace_preserves_previous_run(tmp_path, monkeypatch):
    store = RunHistory(tmp_path)
    store.save(run(1))

    def disk_failure(source, target):
        raise OSError("out of disk space")

    monkeypatch.setattr(history.os, "replace", disk_failure)
    with pytest.raises(ValueError):
        store.save(run(2))
    assert load(store, run(1)) == [run(1)]
    assert not list(tmp_path.glob(".dbt-runs-*.tmp"))


def test_protected_target_history_keeps_notice_without_exception_details(tmp_path):
    notice = "PROTECTED: dbt target blocked; nothing was executed."
    record = run(status="failed", exit_code=-1, messages=[notice, notice + " private-target-host"])
    store = RunHistory(tmp_path)
    store.save(record)
    assert load(store, record) == [replace(record, messages=[notice])]
