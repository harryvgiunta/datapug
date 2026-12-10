"""Two independent native sessions sharing one on-disk workspace; no drivers or SQL."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier

import pytest

from datapug.storage import WorkspaceStore
from datapug.tui.session import Session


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


def test_closed_selection_survives_unrelated_concurrent_draft_and_setting(tmp_path):
    setup, _ = _two_pages(tmp_path)
    setup.save_workspace(open_pages=["b"])
    closer, editor = Session(data_dir=tmp_path), Session(data_dir=tmp_path)
    closer.save_workspace(document=None, document_id="", cursor=[0, 0], open_pages=[])
    key = editor.source_key()
    states = deepcopy(editor.workspace["source_workspaces"])
    states[key]["query_timeout_seconds"] = 72
    editor.save_workspace(source_workspaces=states, document="concurrent draft")

    restored = Session(data_dir=tmp_path)
    assert restored.workspace["document_id"] == "" and restored.workspace["document"] is None
    assert restored.open_page_ids() == []
    assert restored.workspace["source_workspaces"][key]["query_timeout_seconds"] == 72
    assert _pages(restored.workspace)["b"]["document"] == "concurrent draft"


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
    before = writer.path.read_bytes()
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
    writer.path.write_bytes(before)
    b.flush_workspace()
    assert _pages(WorkspaceStore(tmp_path).document)["a"]["document"] == "still in my editor"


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


@pytest.mark.parametrize("endpoint", ["models/old.sql", "models/new.sql"])
def test_file_move_guard_refuses_unseen_link_at_either_endpoint(tmp_path, endpoint):
    mover, other = _two_pages(tmp_path)
    home = str(tmp_path)
    old, new = "models/old.sql", "models/new.sql"
    other.save_workspace(document_id="unseen", document="unsaved work",
                         dbt_file={"project_dir": home, "path": endpoint, "revision": ""})
    # Advancing a private writer's generation does not mean it has seen the other page.
    mover.save_workspace(explorer_tab="dbt")
    with pytest.raises(ValueError, match="linked page"):
        with mover.guard_dbt_files(home, old, new):
            pytest.fail("an unseen linked page must block before the file move")
    reopened = _pages(Session(data_dir=tmp_path).workspace)["unseen"]
    assert (reopened["dbt_file"]["path"], reopened["document"]) == (endpoint, "unsaved work")


@pytest.mark.parametrize("paths", [("models/old.sql",), ("models/old.sql", "models/new.sql")], ids=["delete", "move"])
def test_file_guard_checks_durable_draft_and_ignores_unrelated_edits(tmp_path, paths):
    setup, _ = _two_pages(tmp_path)
    link = {"project_dir": str(tmp_path), "path": paths[0], "revision": ""}
    setup.save_workspace(dbt_file=link)
    reviewer, other = Session(data_dir=tmp_path), Session(data_dir=tmp_path)
    other.save_workspace(document_id="a", document="unrelated draft", dbt_file={**link, "path": "models/other.sql"})
    with reviewer.guard_dbt_files(str(tmp_path), *paths):
        pass  # This update is not an endpoint conflict.
    other.save_workspace(document_id="b", document="dirty linked draft")
    with pytest.raises(ValueError, match="linked page"):
        with reviewer.guard_dbt_files(str(tmp_path), *paths):
            pytest.fail("an unseen draft on a reviewed file must block the change")


def test_guard_keeps_ownership_across_reentrant_save_and_releases_on_failure(tmp_path, monkeypatch):
    mover, other = _two_pages(tmp_path)
    monkeypatch.setattr(other._workspace, "_lock_timeout", 0.0)
    with pytest.raises(RuntimeError, match="move aborted"):
        with mover.guard_dbt_files(str(tmp_path), "models/old.sql", "models/new.sql"):
            mover.save_workspace(explorer_tab="dbt")
            with pytest.raises(ValueError, match="busy"):
                other.save_workspace(document_id="a", document="waiting draft")
            raise RuntimeError("move aborted")
    other.flush_workspace()
    assert _pages(Session(data_dir=tmp_path).workspace)["a"]["document"] == "waiting draft"


def test_stale_linked_edit_after_move_keeps_canonical_path_and_reuses_unlinked_draft(tmp_path):
    setup = Session(data_dir=tmp_path)
    old, new = "models/old.sql", "models/new.sql"
    home = str(tmp_path)
    link = {"project_dir": home, "path": old, "revision": "a" * 64}
    setup.save_workspace(document_id="model", document="authored", dbt_file=link, open_pages=["model"])
    mover, stale = Session(data_dir=tmp_path), Session(data_dir=tmp_path)
    with mover.guard_dbt_files(home, old, new):
        mover.save_workspace(dbt_file={**link, "path": new})
    stale.save_workspace(explorer_tab="dbt")
    stale.save_workspace(document="draft from the stale editor")

    recovery_id = stale.workspace["document_id"]
    assert recovery_id != "model" and stale.take_workspace_notice()
    reopened = Session(data_dir=tmp_path)
    assert stale.open_page_ids() == reopened.open_page_ids() == [recovery_id]
    pages = _pages(reopened.workspace)
    assert pages["model"]["dbt_file"] == {**link, "path": new}
    assert pages["model"]["document"] == "authored"
    assert pages[recovery_id]["document"] == "draft from the stale editor"
    assert "dbt_file" not in pages[recovery_id]
    stale.save_workspace(document="more typing")
    mover.save_workspace(page_details={"pinned": True})
    saved = Session(data_dir=tmp_path).workspace
    pages = _pages(saved)
    assert set(pages) == {"model", recovery_id}
    assert pages["model"]["dbt_file"]["path"] == new and pages["model"]["pinned"]
    assert pages[recovery_id]["document"] == "more typing" and "dbt_file" not in pages[recovery_id]


def test_file_move_guard_preserves_corrupt_external_workspace(tmp_path):
    mover, _ = _two_pages(tmp_path)
    mover._workspace.path.write_bytes(b"invalid workspace")
    with pytest.raises(ValueError, match="repair"):
        with mover.guard_dbt_files(str(tmp_path), "models/old.sql", "models/new.sql"):
            pytest.fail("a corrupt workspace must block the move")
    assert mover._workspace.path.read_bytes() == b"invalid workspace"


@pytest.mark.parametrize("close", [False, True])
def test_changes_staged_during_move_recovery_never_republish_stale_path(tmp_path, monkeypatch, close):
    setup, _ = _two_pages(tmp_path)
    old = {"project_dir": str(tmp_path), "path": "models/old.sql", "revision": ""}
    new = {**old, "path": "models/new.sql"}
    setup.save_workspace(dbt_file=old)
    mover, stale = Session(data_dir=tmp_path), Session(data_dir=tmp_path)
    with mover.guard_dbt_files(str(tmp_path), old["path"], new["path"]):
        mover.save_workspace(dbt_file=new)
    save = stale._workspace.save

    def stage_while_saving(document):
        save(document)
        if close:
            stale.stage_workspace(pages=[_pages(stale.workspace)["a"]], document_id="a", document="first")
        else:
            stale.stage_workspace(document="the latest keystroke")

    with monkeypatch.context() as patch:
        patch.setattr(stale._workspace, "save", stage_while_saving)
        stale.save_workspace(document="the stale edit")
    stale.flush_workspace()
    saved = Session(data_dir=tmp_path).workspace
    pages = _pages(saved)
    assert pages["b"]["dbt_file"] == new and pages["b"]["document"] == "second"
    if close:
        assert set(pages) == {"a", "b"}
        assert saved["document_id"] == "a"
    else:
        draft = pages[saved["document_id"]]
        assert len(pages) == 3 and "dbt_file" not in draft
        assert draft["document"] == "the latest keystroke"


def test_folder_guard_rejects_new_linked_page_inside_deleted_folder(tmp_path):
    first, other = _two_pages(tmp_path)
    other.save_workspace(dbt_file={"project_dir": str(tmp_path), "path": "models/oops/new_model.sql", "revision": ""})
    with pytest.raises(ValueError, match="changed in another workspace session"):
        with first.guard_dbt_files(str(tmp_path), folders=("models/oops",)):
            pytest.fail("a newly linked page inside the folder must block folder deletion")
    # A linked page in a sibling folder with a shared prefix must not trigger the guard.
    with first.guard_dbt_files(str(tmp_path), folders=("models/oop",)):
        pass
