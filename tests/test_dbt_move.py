"""Reviewed dbt directory moves never rewrite model contents or neighboring files."""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_ignore import DbtIgnore
from datapug_dbt.dbt_move import apply_file_move, plan_file_move
from tests.test_dbt_exchange import project, put


@pytest.mark.parametrize(("suffix", "full"), [("py", False), ("sql", True)])
def test_model_move_preserves_bytes_mode_and_neighbors(tmp_path, suffix, full):
    root = project(tmp_path, extra={"model-paths": ["transform/core", "marts"]})
    source = f"transform/core/orders.{suffix}"
    src = put(root, source, "\ufeff# caf\u00e9\r\n# {{ ref('orders') }}\n")
    src.chmod(0o750)
    data, mode = src.read_bytes(), stat.S_IMODE(src.stat().st_mode)
    consumer = put(root, "marts/report.sql", "select * from {{ ref('orders') }}\n")
    props = put(root, "transform/core/schema.yml", "models: [{name: orders}]\r\n")
    files = DbtFiles(root)
    folder = "marts/survey/new"
    expected = f"{folder}/orders.{suffix}"
    move = plan_file_move(files, source, expected if full else folder + "/", model_only=True, occupied=[source])
    assert (move.source, move.destination, move.before, move.root) == (source, expected, files.read(source), root)
    assert not (root / "marts/survey").exists() and src.read_bytes() == data
    saved = apply_file_move(files, move, dirty=["docs/unrelated.md"], occupied=[source])
    dest = root / expected
    assert not src.exists() and saved == move.before == files.read(expected)
    assert dest.read_bytes() == data and stat.S_IMODE(dest.stat().st_mode) == mode
    assert not list(src.parent.glob(".datapug-move-*"))
    assert consumer.read_bytes() == b"select * from {{ ref('orders') }}\n"
    assert props.read_bytes() == b"models: [{name: orders}]\r\n"


@pytest.mark.parametrize(("source", "folder"), [("docs/a.md", "."), ("seeds/a.csv", "archive"),
                                               ("models/schema.yml", "other"), ("macros/a.sql", "tools")])
def test_non_model_moves_accept_editable_project_files(tmp_path, source, folder):
    root = project(tmp_path)
    src = put(root, source, "saved\n")
    files = DbtFiles(root)
    with pytest.raises(DbtError, match="model-path"):
        plan_file_move(files, source, folder, model_only=True)
    move = plan_file_move(files, source, folder)
    apply_file_move(files, move)
    assert not src.exists() and (root / folder / src.name).read_bytes() == b"saved\n"


@pytest.mark.parametrize("phase", ["plan", "apply"])
@pytest.mark.parametrize("collision", ["disk", "versioned", "occupied", "dirty"])
def test_entering_model_scope_refuses_model_name_collision(tmp_path, phase, collision):
    root = project(tmp_path, extra={"model-paths": ["warehouse", "marts"]})
    src = put(root, "analyses/orders.sql", "select 1\n")
    files = DbtFiles(root)
    if phase == "apply":
        move = plan_file_move(files, "analyses/orders.sql", "warehouse/new")
    pages = {}
    if collision in {"dirty", "occupied"}:
        pages[collision] = ["marts/history/ORDERS.py"]
    elif collision == "disk":
        other = put(root, "marts/history/ORDERS.py", "# existing\n")
    else:
        other = put(root, "marts/schema.yml", "models: [{name: Orders, versions: [{v: 1, defined_in: history}]}]\n")
    with pytest.raises(DbtError, match="already (exists|has an open page)"):
        if phase == "plan":
            plan_file_move(files, "analyses/orders.sql", "warehouse/new", **pages)
        else:
            apply_file_move(files, move, **pages)
    assert src.read_bytes() == b"select 1\n" and not (root / "warehouse/new").exists()
    if collision == "disk":
        assert other.read_bytes() == b"# existing\n"


def test_entering_model_scope_requires_valid_model_name(tmp_path):
    root = project(tmp_path)
    src = put(root, "analyses/9-bad.py", "# original\n")
    with pytest.raises(DbtError, match="model name"):
        plan_file_move(DbtFiles(root), "analyses/9-bad.py", "models/new")
    assert src.read_bytes() == b"# original\n" and not (root / "models/new").exists()


def test_new_model_collision_during_publication_leaves_both_originals(tmp_path, monkeypatch):
    root = project(tmp_path)
    src = put(root, "analyses/orders.sql", "select 1\n")
    files = DbtFiles(root)
    move = plan_file_move(files, "analyses/orders.sql", "models/new")
    link = os.link

    def publish(old, new):
        link(old, new)
        put(root, "models/late/ORDERS.py", "# competing model\n")

    monkeypatch.setattr(os, "link", publish)
    with pytest.raises(DbtError, match="already exists"):
        apply_file_move(files, move)
    assert src.read_bytes() == b"select 1\n" and not (root / "models/new").exists()
    assert (root / "models/late/ORDERS.py").read_bytes() == b"# competing model\n"


def test_models_prune_ignored_directory_before_walking_it(tmp_path, monkeypatch):
    root = project(tmp_path)
    put(root, ".gitignore", "vendor/\n")
    put(root, "models/visible.sql", "select 1")
    for i in range(8):
        put(root, f"models/vendor/hidden_{i}.sql", "select 2")
    files = DbtFiles(root)
    monkeypatch.setattr("datapug_dbt.dbt_files._TREE_LIMIT", 6)
    with pytest.raises(DbtError, match="entry limit"):
        files.models()
    assert files.models(ignore_directory=DbtIgnore(files).git_ignored) == ("models/visible.sql",)


@pytest.mark.parametrize("destination", ["models", "models/model.py", "models/sub/rename.py", "models/./sub",
                                         "models//sub", "models/sub//", "models/../other", "/outside", "C:/folder",
                                         "models\\sub", "models/.hidden", "models/__pycache__", "models/CON",
                                         "docs", "generated", "target/report"])
def test_move_refuses_unsafe_or_non_model_destination(tmp_path, destination):
    root = project(tmp_path, extra={"target-path": "generated"})
    src = put(root, "models/model.py", "model = 1\n")
    with pytest.raises(DbtError):
        plan_file_move(DbtFiles(root), "models/model.py", destination)
    assert src.read_bytes() == b"model = 1\n"


@pytest.mark.parametrize("source", ["MODELS/file.py", "models/File.py"])
def test_move_rejects_noncanonical_source_alias(tmp_path, source):
    root = project(tmp_path)
    src = put(root, "models/file.py", "saved\n")
    alias = root / source
    if not alias.exists():
        pytest.skip("This filesystem does not resolve differently cased names to the same entry.")
    assert alias.samefile(src)
    with pytest.raises(DbtError, match="exact on-disk spelling"):
        plan_file_move(DbtFiles(root), source, "models/new", occupied=["models/file.py"])
    assert src.read_bytes() == b"saved\n" and not (root / "models/new").exists()


@pytest.mark.parametrize("source", ["dbt_project.yml", ".gitignore", "docs/.gitignore", ".dbtignore",
                                    "selectors.yml", "dependencies.yml", "packages.yml", "package-lock.yml",
                                    "profiles.yml", "tools/Profiles.yaml", "output/note.md", "docs/./note.md"])
def test_move_refuses_control_excluded_and_noncanonical_sources(tmp_path, source):
    root = project(tmp_path, extra={"log-path": "output"})
    if source != "dbt_project.yml":
        put(root, source, "original\n")
    with pytest.raises(DbtError):
        plan_file_move(DbtFiles(root), source, "new")
    assert not (root / "new").exists()


@pytest.mark.parametrize(("control", "rule"), [(".dbtignore", "models/file.py\n"),
                                             ("models/.gitignore", "file.py\n"),
                                             ("models/new/.gitignore", "sub/\n"),
                                             (".dbtignore", "models/new/\n")])
def test_move_honors_ignores_at_both_endpoints(tmp_path, control, rule):
    root = project(tmp_path)
    put(root, "models/file.py", "model = 1\n")
    files = DbtFiles(root)
    move = plan_file_move(files, "models/file.py", "models/new/sub")
    put(root, control, rule)
    with pytest.raises(DbtError, match="ignore"):
        apply_file_move(files, move)
    assert (root / move.source).exists() and not (root / "models/new/sub").exists()


@pytest.mark.parametrize(("argument", "conflict"), [
    ("dirty", "models/file.py"), ("dirty", "dbt_project.yml"), ("dirty", ".dbtignore"),
    ("dirty", "models/new/.gitignore"), ("dirty", "models/.gitignore"), ("dirty", "models/new/file.py"),
    ("occupied", "models/new/FILE.py"), ("occupied", "models/new/file.py/sub.md"), ("occupied", "models/new"),
])
def test_move_rechecks_conflicting_pages_at_apply(tmp_path, argument, conflict):
    root = project(tmp_path)
    put(root, "models/file.py", "model = 1\n")
    files = DbtFiles(root)
    move = plan_file_move(files, "models/file.py", "models/new")
    with pytest.raises(DbtError, match="page"):
        apply_file_move(files, move, **{argument: [conflict]})
    assert (root / move.source).exists() and not (root / "models/new").exists()


@pytest.mark.parametrize("change", ["bytes", "bom", "replacement", "destination", "configuration", "project"])
def test_apply_refuses_stale_move_without_writes(tmp_path, change):
    root = project(tmp_path)
    src = put(root, "models/file.py", "1\r\n")
    files = DbtFiles(root)
    move = plan_file_move(files, "models/file.py", "models/new")
    if change == "bytes":
        src.write_bytes(b"2\n")
    elif change == "bom":
        src.write_bytes(b"\xef\xbb\xbf1\r\n")
    elif change == "replacement":
        put(root, "other.py", "1\r\n").replace(src)
    elif change == "destination":
        put(root, move.destination, "")
    elif change == "configuration":
        put(root, "dbt_project.yml", "name: demo\nmodel-paths: [warehouse]\n")
    else:
        put(tmp_path, "dbt_project.yml", "name: other\n")
        files = DbtFiles(tmp_path)
    source_bytes = src.read_bytes()
    with pytest.raises(DbtError):
        apply_file_move(files, move)
    assert src.read_bytes() == source_bytes
    if change == "destination":
        assert (root / move.destination).read_bytes() == b""
    else:
        assert not (root / "models/new").exists()


@pytest.mark.parametrize("endpoint", ["source", "destination"])
def test_apply_rejects_replaced_directory_link(tmp_path, endpoint):
    root = project(tmp_path)
    src = put(root, "models/old/file.py", "saved\n")
    files = DbtFiles(root)
    move = plan_file_move(files, "models/old/file.py", "models/new/sub")
    outside = tmp_path / "outside"
    folder = root / ("models/old" if endpoint == "source" else "models/new")
    if endpoint == "source":
        src.parent.rename(outside)
    else:
        outside.mkdir()
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(folder), str(outside)], check=True, capture_output=True)
        assert folder.is_junction()
    else:
        folder.symlink_to(outside, target_is_directory=True)
        assert folder.is_symlink()
    with pytest.raises(DbtError, match="Symlink/junction"):
        apply_file_move(files, move)
    assert src.read_bytes() == b"saved\n" and not (outside / "sub").exists()


def test_exclusive_move_loses_race_without_overwrite(tmp_path, monkeypatch):
    root = project(tmp_path)
    src = put(root, "models/file.py", "original\n")
    files = DbtFiles(root)
    move = plan_file_move(files, "models/file.py", "models/sub")
    link = os.link

    def collide(old, new):
        new.write_bytes(b"late creation")
        link(old, new)

    monkeypatch.setattr(os, "link", collide)
    with pytest.raises(DbtError):
        apply_file_move(files, move)
    assert src.read_bytes() == b"original\n" and (root / move.destination).read_bytes() == b"late creation"


@pytest.mark.parametrize("interference", ["locked", "replaced_destination", "missing_source"])
def test_failed_source_removal_rolls_back_only_our_copy(tmp_path, monkeypatch, interference):
    root = project(tmp_path)
    src = put(root, "models/file.py", "original\n")
    files = DbtFiles(root)
    move = plan_file_move(files, "models/file.py", "models/new/sub")
    dst = root / move.destination
    rename = Path.rename

    def refuse(path, target):
        if path == src:
            if interference == "replaced_destination":
                dst.unlink()
                dst.write_bytes(b"replacement")
            elif interference == "missing_source":
                src.unlink()
            raise PermissionError("source capture refused")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", refuse)
    with pytest.raises(DbtError, match="Could not move" if interference == "locked" else "Rollback incomplete"):
        apply_file_move(files, move)
    if interference == "locked":
        assert not (root / "models/new").exists() and src.read_bytes() == b"original\n"
    elif interference == "replaced_destination":
        assert dst.read_bytes() == b"replacement" and src.read_bytes() == b"original\n"
    else:
        assert not src.exists() and dst.read_bytes() == b"original\n"


@pytest.mark.parametrize("recreated", [False, True])
def test_source_save_at_capture_boundary_is_restored_or_retained(tmp_path, monkeypatch, recreated):
    root = project(tmp_path)
    src = put(root, "models/file.py", "original\n")
    files = DbtFiles(root)
    move = plan_file_move(files, "models/file.py", "models/new")
    newer = b"\xef\xbb\xbf# local edit\r\n"
    save = tmp_path / "staged.py"
    save.write_bytes(newer)
    save.chmod(0o750)
    mode = stat.S_IMODE(save.stat().st_mode)
    rename = Path.rename

    def edit_at_capture(path, target):
        if path == src:
            save.replace(src)
        captured = rename(path, target)
        if path == src and recreated:
            src.write_bytes(b"another edit")
        return captured

    monkeypatch.setattr(Path, "rename", edit_at_capture)
    with pytest.raises(DbtError, match="Rollback incomplete") as error:
        apply_file_move(files, move)
    assert (root / move.destination).read_bytes() == b"original\n"
    if recreated:
        assert src.read_bytes() == b"another edit"
        saved, = src.parent.glob(".datapug-move-*/source")
        assert saved.relative_to(root).as_posix() in str(error.value)
    else:
        saved = src
        assert not list(src.parent.glob(".datapug-move-*"))
    assert saved.read_bytes() == newer and stat.S_IMODE(saved.stat().st_mode) == mode


def test_rollback_restores_destination_saved_at_removal_boundary(tmp_path, monkeypatch):
    root = project(tmp_path)
    src = put(root, "models/file.py", "original\n")
    files = DbtFiles(root)
    move = plan_file_move(files, "models/file.py", "models/new")
    dst = root / move.destination
    replacement = tmp_path / "saved.py"
    replacement.write_bytes(b"new destination")
    rename = Path.rename

    def interfere(path, target):
        if path == src:
            raise PermissionError("source locked")
        if path == dst:
            replacement.replace(dst)
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", interfere)
    with pytest.raises(DbtError, match="Rollback incomplete"):
        apply_file_move(files, move)
    assert src.read_bytes() == b"original\n" and dst.read_bytes() == b"new destination"
    assert not list(src.parent.glob(".datapug-move-*"))
