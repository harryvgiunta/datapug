"""Filesystem boundaries for manual and AI-initiated dbt file creation."""
from __future__ import annotations

import os
import subprocess

import pytest

from d8r.dbt import DbtError
from d8r.dbt_create import create_project_file
from d8r.dbt_files import DbtFiles, file_revision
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
                                  ("warehouse/marts/daily/totals", "warehouse/marts/daily/totals.sql")]:
        relative, saved = create_project_file(files, destination, body, model=True)
        assert relative == expected and saved == files.read(expected)
        assert (root / relative).read_bytes() == body.encode()
    with pytest.raises(DbtError, match="model-path"):
        create_project_file(files, "models/wrong.sql", body, model=True)
    assert not (root / "models/wrong.sql").exists()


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
