"""Filesystem boundaries for manual and AI-initiated dbt file creation."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_create import ArtifactFolder, create_project_file, project_file_destination
from datapug_dbt.dbt_edits import DbtDraft, save_dbt_drafts
from datapug_dbt.dbt_files import DbtFile, DbtFiles, file_revision
from tests.test_dbt_exchange import project, put


def test_default_roots_and_empty_files(tmp_path):
    put(tmp_path, "dbt_project.yml", "name: sample\n")
    files = DbtFiles(tmp_path)
    path, saved = create_project_file(files, "my_model", "", model=True)
    assert path == "models/my_model.sql"
    assert saved == files.read(path) and saved.revision == file_revision("")
    assert (tmp_path / path).read_bytes() == b""
    path, saved = create_project_file(files, "docs/team/intro.md", "# Notes\r\n", model=False)
    assert path == "docs/team/intro.md" and (tmp_path / path).read_bytes() == b"# Notes\r\n"
    assert saved == files.read(path)


def test_custom_roots_and_nested_model_path(tmp_path):
    root = project(tmp_path, extra={"model-paths": ["transform/core", "warehouse/marts"]})
    files = DbtFiles(root)
    body = "select * from {{ ref('staged') }}\n"
    for destination, expected in [("sample.sql", "transform/core/sample.sql"),
                                  ("survey/weekly", "transform/core/survey/weekly.sql"),
                                  ("warehouse/marts/daily/totals", "warehouse/marts/daily/totals.sql")]:
        relative, saved = create_project_file(files, destination, body, model=True)
        assert relative == expected and saved == files.read(expected)
        assert (root / relative).read_bytes() == body.encode()
    with pytest.raises(DbtError, match="model-path"):
        project_file_destination(files, "models/wrong.sql", model=True)  # Reviewed project paths are not rebased.
    assert not (root / "models/wrong.sql").exists()


def test_selected_model_folder_accepts_its_canonical_receipt_but_not_another_root(tmp_path):
    files = DbtFiles(project(tmp_path, extra={'model-paths': ['models', 'warehouse']}))
    folder = ArtifactFolder('model', Path('warehouse/marts'))
    for proposed in ('daily', 'warehouse/marts/daily.sql'):
        assert project_file_destination(files, proposed, model=True, folder=folder,
                                        requested_model='daily') == 'warehouse/marts/daily.sql'
    for elsewhere in ('models/daily.sql', 'warehouse/another/daily.sql', '../daily.sql'):
        with pytest.raises(DbtError):
            project_file_destination(files, elsewhere, model=True, folder=folder)
    assert not list(files.root.rglob('*.sql'))


@pytest.mark.parametrize(("destination", "model"), [
    ("/escape.sql", True), ("../escape.sql", False), ("C:/outside.sql", True),
    ("models\\escape.sql", True), (".git/config.yml", False), (".gitignore", False),
    ("models/.hidden.sql", True), ("models/./bad.sql", True), ("models//bad.sql", True),
    ("models/", True), ("profiles.yml", False), ("data/PROFILES.yaml", False),
    ("notes.exe", False), ("README", False), ("models/CON.sql", True), ("NUL/x.md", False),
    ("logs/report.sql", False), ("target/compiled/mine.sql", False), ("dbt_packages/readme.md", False),
    ("output/build/generated.sql", False), ("models/profit-margin.sql", False), ("9bad", True),
    ("model.py", True), ("nested.sql/child.", False),
])
def test_refuses_unsafe_destinations_before_writing(tmp_path, destination, model):
    root = project(tmp_path, extra={"target-path": "output/build"})
    files = DbtFiles(root)
    original = set(tmp_path.rglob("*"))
    with pytest.raises(DbtError):
        create_project_file(files, destination, "", model=model)
    assert set(tmp_path.rglob("*")) == original


def test_respects_root_and_nested_ignore_rules(tmp_path):
    root = project(tmp_path)
    put(root, ".dbtignore", "models/dbt_*\n")
    put(root, ".gitignore", "out/\n")
    put(root, "models/analytics/.gitignore", "*.sql\n!keep.sql\n")
    files = DbtFiles(root)
    for dest, model in [("dbt_internal", True), ("out/new/doc.md", False), ("models/analytics/new.sql", True)]:
        with pytest.raises(DbtError, match="ignore"):
            create_project_file(files, dest, "", model=model)
    assert create_project_file(files, "models/analytics/keep.sql", "", model=True)[0] == "models/analytics/keep.sql"
    assert not (root / "models/dbt_internal.sql").exists() and not (root / "out").exists()


@pytest.mark.parametrize("original", ["", "previous bytes\n"])
def test_never_replaces_an_existing_file(tmp_path, original):
    root = project(tmp_path)
    existing = put(root, "models/already.sql", original)
    with pytest.raises(DbtError, match="already exists"):
        create_project_file(DbtFiles(root), "already", "replacement", model=True)
    assert existing.read_bytes() == original.encode()


@pytest.mark.parametrize(("destination", "model"), [("orders", True), ("models/sub/orders.sql", False),
                                                    ("models/orders.py", False)])
def test_no_duplicate_name_across_roots_extensions_or_pages(tmp_path, destination, model):
    root = project(tmp_path, extra={"model-paths": ["models", "other/core"]})
    files = DbtFiles(root)
    conflict = "other/core/staging/ORDERS.py"
    with pytest.raises(DbtError, match="open page"):
        create_project_file(files, destination, "", model=model, occupied=iter([conflict]))
    put(root, conflict, "# python model\n")
    with pytest.raises(DbtError, match="already exists"):
        create_project_file(files, destination, "", model=model)
    assert not list((root / "models").iterdir())
    # A similarly named analysis is not another model.
    assert create_project_file(files, "analyses/orders.sql", "", model=False)[0] == "analyses/orders.sql"


def test_logical_name_of_versioned_model_is_occupied(tmp_path):
    root = project(tmp_path)
    put(root, "models/history/previous.py", "# model\n")
    put(root, "models/properties.yml", "models: [{name: orders, versions: [{v: 1, defined_in: previous}]}]\n")
    with pytest.raises(DbtError, match="Versioned model"):
        create_project_file(DbtFiles(root), "orders", "", model=True)
    assert not (root / "models/orders.sql").exists()


@pytest.mark.parametrize(("destination", "occupied"), [
    ("docs/notes.md", "docs/Notes.md"), ("docs/notes.md/new.md", "docs/notes.md"),
    ("docs/notes.md", "docs/notes.md/new.md"),
])
def test_preserves_conflicting_open_pages(tmp_path, destination, occupied):
    root = project(tmp_path)
    with pytest.raises(DbtError, match="open project page"):
        create_project_file(DbtFiles(root), destination, "", model=False, occupied=[occupied])
    assert not (root / "docs").exists()


def test_refuses_linked_directory_without_writing_outside(tmp_path):
    root = project(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "models" / "linked"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(DbtError, match="Symlink/junction"):
        create_project_file(DbtFiles(root), "models/linked/report", "", model=True)
    assert not list(outside.iterdir())


def test_exclusive_publication_loses_race_without_clobbering(tmp_path, monkeypatch):
    root = project(tmp_path)
    files = DbtFiles(root)
    competitor = root / "models/report.sql"
    link = os.link

    def publish_after_competitor(source, destination):
        assert destination == competitor
        competitor.write_bytes(b"concurrent creation\r\n")
        link(source, destination)

    monkeypatch.setattr(os, "link", publish_after_competitor)
    with pytest.raises(DbtError, match="Could not save"):
        create_project_file(files, "report", "select 1\n", model=True)
    assert competitor.read_bytes() == b"concurrent creation\r\n"
    assert list(competitor.parent.iterdir()) == [competitor]


def test_staged_model_and_properties_apply_together(tmp_path):
    root = project(tmp_path)
    files = DbtFiles(root)
    path = project_file_destination(files, "report", model=True)
    model = DbtDraft(path, DbtFile("", ""), "select 1\n", new_model=True)
    props = DbtDraft("models/report.yml", DbtFile("", ""), "models: [{name: report}]\n")
    assert not list((root / "models").iterdir())
    assert save_dbt_drafts(files, (model, props)) == {d.path: files.read(d.path) for d in (model, props)}


@pytest.mark.parametrize("conflict", ["revision", "ignore", "model-path", "occupied", "duplicate", "invalid text"])
def test_bundle_preflights_every_destination(tmp_path, monkeypatch, conflict):
    root = project(tmp_path)
    files = DbtFiles(root)
    path = project_file_destination(files, "report", model=True)
    new = DbtDraft(path, DbtFile("", ""), "select 1", new_model=True)
    yaml = put(root, "models/schema.yml", "version: 2\n")
    props = DbtDraft("models/schema.yml", files.read("models/schema.yml"), "version: 2\nmodels: []\n")
    drafts, occupied = (new, props), ()
    if conflict == "revision":
        yaml.write_bytes(b"# concurrent edit\n")
    elif conflict == "ignore":
        put(root, ".gitignore", "models/schema.yml\n")
    elif conflict == "model-path":
        put(root, "dbt_project.yml", "name: demo\nmodel-paths: [warehouse]\n")
    elif conflict == "occupied":
        occupied = ("models/other/REPORT.py",)
    elif conflict == "duplicate":
        drafts += (DbtDraft("models/SCHEMA.yml", props.before, ""),)
    else:
        drafts = (new, DbtDraft(props.path, props.before, "\0"))
    original = yaml.read_bytes()
    monkeypatch.setattr(DbtFiles, "_publish", lambda *a, **kw: pytest.fail("published before checking all drafts"))
    with pytest.raises(DbtError):
        save_dbt_drafts(files, drafts, occupied=occupied)
    assert not (root / path).exists() and yaml.read_bytes() == original


def test_bundle_collision_restores_disk_bytes_not_dirty_editor(tmp_path, monkeypatch):
    root = project(tmp_path)
    files = DbtFiles(root)
    schema = root / "models/schema.yml"
    original = b"\xef\xbb\xbfversion: 2\r\n"
    schema.write_bytes(original)
    disk = files.read("models/schema.yml")
    dirty = DbtFile(disk.text + "# unsaved\r\n", disk.revision, disk.bom)
    props = DbtDraft("models/schema.yml", dirty, dirty.text + "models: []\r\n")
    companion = DbtDraft("tests/custom/report_test.sql", DbtFile("", ""), "select 0\n")
    model = DbtDraft("models/report.sql", DbtFile("", ""), "select 1\n", new_model=True)
    link = os.link

    def race(source, dest):
        if dest == root / model.path:
            assert files.read(props.path).text == props.text and files.read(companion.path).text == companion.text
            dest.write_bytes(b"concurrent creation\n")
        link(source, dest)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(DbtError, match="No reviewed changes were left"):
        save_dbt_drafts(files, (props, companion, model))
    assert schema.read_bytes() == original and props.before == dirty
    assert not (root / "tests").exists()
    assert (root / model.path).read_bytes() == b"concurrent creation\n"


def test_rollback_preserves_concurrent_replacement_even_with_identical_text(tmp_path, monkeypatch):
    root = project(tmp_path)
    files = DbtFiles(root)
    first = DbtDraft("models/first.yml", DbtFile("", ""), "models: []\n")
    last = DbtDraft("models/last.yml", DbtFile("", ""), "models: []\n")
    link = os.link

    def race(source, dest):
        if dest == root / last.path:
            other = put(root, "concurrent.yml", first.text)
            other.replace(root / first.path)
            raise PermissionError("publication refused")
        link(source, dest)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(DbtError, match=r"Rollback incomplete; inspect: models/first.yml"):
        save_dbt_drafts(files, (first, last))
    assert files.read(first.path).text == first.text and not (root / last.path).exists()
