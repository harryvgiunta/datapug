"""Two independent native sessions sharing one on-disk workspace; no drivers or SQL."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier

import pytest

from d8r.storage import WorkspaceStore
from d8r.tui.session import Session


def _pages(workspace):
    return {p["id"]: p for p in workspace["pages"]}


def _two_pages(directory):
    setup = Session(data_dir=directory)
    setup.save_workspace(document_id="a", document="first")
    setup.save_workspace(document_id="b", document="second")
    return Session(data_dir=directory), Session(data_dir=directory)


def test_two_sessions_keep_private_navigation_and_independent_durable_pages(tmp_path):
    a, b = _two_pages(tmp_path)
    ready = Barrier(2)

    def change(session, identity, tab):
        ready.wait(timeout=3)
        session.save_workspace(document_id=identity, document=identity, explorer_tab=tab,
                               page_details={"pinned": True})

    with ThreadPoolExecutor(2) as workers:
        first = workers.submit(change, a, "a", "dbt")
        second = workers.submit(change, b, "b", "pages")
        first.result()
        second.result()

    for session, identity in ((b, "b"), (a, "a"), (a, "a"), (b, "b")):
        session.save_workspace(document=session.workspace["document"] + "!")
        assert session.workspace["document_id"] == identity
        assert not session.take_workspace_notice()
    assert (a.workspace["explorer_tab"], b.workspace["explorer_tab"]) == ("dbt", "pages")
    restored = Session(data_dir=tmp_path).workspace
    assert {k: (p["document"], p["pinned"]) for k, p in _pages(restored).items()} == {
        "a": ("a!!", True), "b": ("b!!", True)}
    assert restored["document_id"] == restored["source_workspaces"][restored["source"]]["document_id"] == "b"
    assert (restored["document"], restored["explorer_tab"]) == ("b!!", "pages")


def test_same_page_draft_collision_keeps_an_unlinked_recoverable_page(tmp_path):
    a, b = _two_pages(tmp_path)
    link = {"project_dir": str(tmp_path), "path": "models/model.sql", "revision": ""}
    views = {"project_dir": str(tmp_path), "jinja": "authored", "sql": "converted"}
    a.save_workspace(document="converted", dbt_file=link, dbt_views=views)
    # Advance B's generation without observing A's draft, then edit that same page.
    b.save_workspace(explorer_tab="dbt")
    b.save_workspace(document="investigation")
    assert b.workspace["document_id"] == "b" and b.workspace["document"] == "investigation"
    copy, = [p for p in b.workspace["pages"] if p["title"].startswith("Recovered:")]
    assert copy["document"] == "converted" and copy["dbt_views"] == views
    assert "dbt_file" not in copy and copy["source"] == b.source_key() and copy["id"] != "b"
    assert b.take_workspace_notice() and not b.take_workspace_notice()

    b.save_workspace(document="next edit")
    a.save_workspace(document_id="a", document="unrelated")
    pages = _pages(Session(data_dir=tmp_path).workspace)
    assert {key: p["document"] for key, p in pages.items()} == {
        "a": "unrelated", "b": "next edit", copy["id"]: "converted"}
    assert pages[copy["id"]] == copy


def test_pin_and_text_merge_without_fork_and_deleted_pages_stay_deleted(tmp_path):
    a, b = _two_pages(tmp_path)
    a.save_workspace(page_details={"pinned": True})
    b.save_workspace(document="new text")
    assert not b.take_workspace_notice()
    assert _pages(WorkspaceStore(tmp_path).document)["b"]["pinned"]
    # Drop B while A still has it selected. Moving around that stale editor
    # must not republish its top-level document mirror over the surviving page.
    b = Session(data_dir=tmp_path)  # This deletion observes both the pin and the text change.
    b.save_workspace(pages=[_pages(b.workspace)["a"]], document_id="a", document="first")
    a.save_workspace(explorer_tab="dbt", cursor=[0, 1])
    a.save_workspace(explorer_tab="functions")
    saved = WorkspaceStore(tmp_path).document
    assert list(_pages(saved)) == ["a"]
    assert (saved["document_id"], saved["document"]) == ("a", "first")
    assert a.workspace["document_id"] == "b"


def test_edited_deleted_page_can_be_duplicated_then_removed_without_restart(tmp_path):
    a, b = _two_pages(tmp_path)
    a.save_workspace(pages=[_pages(a.workspace)["a"]], document_id="a", document="first")
    with pytest.raises(ValueError, match="duplicate this page"):
        b.save_workspace(document="local changes")
    # Duplicate navigates to the new page; deleting the disputed original then
    # allows the staged copy and the shared workspace to be saved together.
    with pytest.raises(ValueError, match="duplicate this page"):
        b.save_workspace(document_id="duplicate", document="local changes")
    b.save_workspace(pages=[p for p in b.workspace["pages"] if p["id"] != "b"])
    assert {key: p["document"] for key, p in _pages(WorkspaceStore(tmp_path).document).items()} == {
        "a": "first", "duplicate": "local changes"}


def test_noncooperating_write_during_merge_is_not_overwritten(tmp_path, monkeypatch):
    a, b = _two_pages(tmp_path)
    a.save_workspace(document="other writer")
    writer = b._workspace
    read = writer._read
    reads = 0

    def racing_read():
        nonlocal reads
        reads += 1
        if reads == 2:  # after validation/merge/fsync, just before replacement
            writer.path.write_bytes(b"external replacement")
        return read()

    monkeypatch.setattr(writer, "_read", racing_read)
    with pytest.raises(ValueError, match="changed outside"):
        b.save_workspace(document_id="a", document="still in my editor")
    assert writer.path.read_bytes() == b"external replacement"
    assert b.workspace["document"] == "still in my editor"
    assert not writer.path.with_suffix(".lock").exists()


def test_duplicate_history_events_and_usage_are_added_once_per_writer(tmp_path):
    a, b = _two_pages(tmp_path)
    key = a.source_key()
    event = {"at": "2026-12-01", "source": a.active_id, "dialect": a.dialect, "rows": 0,
             "ms": 1.5, "doc": "a repeated query", "target": key}
    for session in (a, b, a):
        session.save_workspace(history=[event, *session.workspace["history"]])
        session.record_ai_accept(key, "inline")
    b.save_workspace(explorer_tab="functions")
    restored = Session(data_dir=tmp_path)
    assert [entry.doc for entry in restored.history] == [event["doc"]] * 3
    assert restored.ai_usage(key)["inline"]["accepts"] == 3


def test_competing_function_drafts_have_a_recoverable_copy_and_in_place_retry(tmp_path):
    a, b = _two_pages(tmp_path)
    draft = dict.fromkeys(("selected", "description", "arguments", "parameters"), "")
    draft.update(identity="form", name="report", source=a.source_key(), cursor=[0, 0])
    a.save_workspace(function_draft={**draft, "body": "first body"}, active_view="function")
    local = {**draft, "body": "second body"}
    with pytest.raises(ValueError, match="Conflicting edits"):
        b.save_workspace(function_draft=local, active_view="function")
    assert b.workspace["function_draft"] == local
    folder, = tmp_path.glob("workspace-recovery-*")
    assert WorkspaceStore(folder).document["function_draft"] == local
    assert WorkspaceStore(tmp_path).document["function_draft"]["body"] == "first body"
    b.save_workspace(function_draft=None, active_view="workspace")
    b.save_workspace(document="back to work")
    saved = Session(data_dir=tmp_path).workspace
    assert saved["document"] == "back to work" and saved["function_draft"]["body"] == "first body"


@pytest.mark.parametrize("bad", [b"{broken", b'{"version":1,"version":1}', b'{"version":2}'])
def test_workspace_refuses_corrupt_external_replacement_and_accepts_repair(tmp_path, bad):
    writer = WorkspaceStore(tmp_path)
    writer.save(writer.document)
    previous = writer.path.read_bytes()
    next_draft = deepcopy(writer.document)
    next_draft.update(document="local draft", document_id="draft")
    writer.path.write_bytes(bad)
    with pytest.raises(ValueError, match="repair"):
        writer.save(next_draft)
    assert writer.path.read_bytes() == bad
    writer.path.write_bytes(previous)
    writer.save(next_draft)
    assert WorkspaceStore(tmp_path).document["document"] == "local draft"
