"""One reviewed local source may disappear; other files and concurrent saves must survive."""
import os
from pathlib import Path
import subprocess

import pytest

from datapug.dbt import DbtError
from datapug.dbt_delete import (
    apply_folder_delete, apply_model_delete, deletable_folders, deletable_models,
    plan_folder_delete, plan_model_delete,
)
from datapug.dbt_files import DbtFiles
from tests.test_dbt_exchange import project, put


@pytest.mark.parametrize('name', ['base.sql', 'base.py'])
def test_delete_only_reviewed_model(tmp_path, name):
    root = project(tmp_path, model_path='transforms/core')
    path = f'transforms/core/{name}'
    source = put(root, path, '\ufeff# model\r\n')
    siblings = {p: put(root, p, text).read_bytes() for p, text in {
        'transforms/core/properties.yml': 'models: [{name: base}]\n',
        'transforms/core/consumer.sql': "select * from {{ ref('base') }}\n",
        'transforms/core/sub/base.sql': 'select 2\n',
        'target/compiled/demo/base.sql': 'select 1\n',
    }.items()}
    siblings['dbt_project.yml'] = (root / 'dbt_project.yml').read_bytes()
    files = DbtFiles(root)
    plan = plan_model_delete(files, path, dirty=('transforms/core/consumer.sql',))
    assert (plan.root, plan.path, plan.before.text, plan.before.bom) == (root, path, '# model\r\n', True)
    assert source.exists()
    apply_model_delete(files, plan, dirty=('other/.gitignore', 'transforms/core/consumer.sql'))
    assert not source.exists()
    assert all((root / p).read_bytes() == data for p, data in siblings.items())
    assert not list(root.rglob('.datapug-*'))


def test_picker_and_review_share_ownership_and_ignore_boundaries(tmp_path):
    root = project(tmp_path, model_path='src', extra={'model-paths': ['src', 'second'], 'target-path': 'src/build'})
    put(root, '.dbtignore', 'src/obsolete.sql\n')
    put(root, 'src/.gitignore', '/private/\n*.py\n!good.py\n')
    put(root, 'src/package/dbt_project.yml', 'name: child\n')
    eligible = ('second/base.sql', 'src/good.py', 'src/sub/base.sql')
    excluded = ('src/package/child.sql', 'src/private/nested.sql', 'src/obsolete.sql', 'src/bad.py',
                'src/.hidden.sql', 'src/node_modules/tool.sql', 'src/build/compiled.sql',
                'macros/not_a_model.sql', 'models/old.sql', 'src/source.yml')
    for path in (*eligible, *excluded):
        put(root, path, 'example\n')
    files = DbtFiles(root)
    assert deletable_models(files) == eligible
    for path in excluded:
        with pytest.raises(DbtError):
            plan_model_delete(files, path)
        assert (root / path).is_file()


@pytest.mark.parametrize('path', ['models//base.sql', './models/base.sql', 'models/base.sql/', 'models/../models/base.sql',
                                  'models\\base.sql', 'MODELS/base.sql', 'models/BASE.sql', 'models/directory.sql',
                                  'models/missing.sql'])
def test_reject_noncanonical_or_nonfile_selection(tmp_path, path):
    root = project(tmp_path)
    source = put(root, 'models/base.sql', 'select 1')
    (root / 'models/directory.sql').mkdir()
    with pytest.raises(DbtError):
        plan_model_delete(DbtFiles(root), path)
    assert source.read_text() == 'select 1'


@pytest.mark.parametrize('page', ['models/stage/base.sql', 'dbt_project.yml', '.dbtignore', '.gitignore',
                                  'models/.gitignore', 'models/stage/.gitignore', 'models/stage/dbt_project.yml'])
def test_dirty_or_stale_pages_block_review_and_apply(tmp_path, page):
    root = project(tmp_path)
    path = 'models/stage/base.sql'
    source = put(root, path, 'select 1')
    files = DbtFiles(root)
    with pytest.raises(DbtError, match='Save or discard'):
        plan_model_delete(files, path, dirty=(page,))
    plan = plan_model_delete(files, path)
    with pytest.raises(DbtError, match='Save or discard'):
        apply_model_delete(files, plan, dirty=(page,))
    assert source.read_text() == 'select 1'


@pytest.mark.parametrize('replacement', [True, False])
def test_review_binds_identity_and_bytes_even_with_same_size_and_mtime(tmp_path, replacement):
    root = project(tmp_path)
    source = put(root, 'models/base.sql', 'select 1')
    files = DbtFiles(root)
    plan = plan_model_delete(files, 'models/base.sql')
    info = source.stat()
    if replacement:
        put(root, 'replacement', 'select 1').replace(source)
    else:
        source.write_bytes(b'select 2')
    os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
    with pytest.raises(DbtError):
        apply_model_delete(files, plan)
    assert source.read_bytes() == (b'select 1' if replacement else b'select 2')


def test_review_not_transferable_to_project_with_same_content(tmp_path):
    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    left, right = project(first), project(second)
    path = 'models/base.sql'
    for root in (left, right):
        put(root, path, 'select 1')
    plan = plan_model_delete(DbtFiles(left), path)
    with pytest.raises(DbtError, match='another dbt project'):
        apply_model_delete(DbtFiles(right), plan)
    assert all((root / path).is_file() for root in (left, right))


@pytest.mark.parametrize(('control', 'text'), [('models/.gitignore', 'base.sql'), ('.dbtignore', 'models/base.sql'),
                                               ('dbt_project.yml', 'name: demo\nmodel-paths: [other]\n'),
                                               ('models/dbt_project.yml', 'name: nested\n')])
@pytest.mark.parametrize('late', [False, True])
def test_policy_changed_since_review_preserves_both_files(tmp_path, monkeypatch, control, text, late):
    root = project(tmp_path)
    source = put(root, 'models/base.sql', '\ufeffselect 1\r\n')
    files = DbtFiles(root)
    plan = plan_model_delete(files, 'models/base.sql')
    if late:
        publish = DbtFiles._publish

        def capture_then_change(*args, **kwargs):
            change = publish(*args, **kwargs)
            put(root, control, text)
            return change

        monkeypatch.setattr(DbtFiles, '_publish', capture_then_change)
    else:
        put(root, control, text)
    with pytest.raises(DbtError):
        apply_model_delete(files, plan)
    assert source.read_bytes() == b'\xef\xbb\xbfselect 1\r\n'
    assert (root / control).read_text() == text
    assert not list(root.rglob('.datapug-*'))


def test_recreated_public_entry_is_never_removed_on_rollback(tmp_path, monkeypatch):
    root = project(tmp_path)
    source = put(root, 'models/base.sql', 'original')
    files = DbtFiles(root)
    plan = plan_model_delete(files, 'models/base.sql')
    publish = DbtFiles._publish

    def capture_then_recreate(*args, **kwargs):
        change = publish(*args, **kwargs)
        source.write_bytes(b'external save')
        return change

    monkeypatch.setattr(DbtFiles, '_publish', capture_then_recreate)
    with pytest.raises(DbtError) as error:
        apply_model_delete(files, plan)
    assert source.read_bytes() == b'external save'
    retained, = root.rglob('captured')
    assert retained.relative_to(root).as_posix() in str(error.value)
    assert retained.read_bytes() == b'original'


def test_linked_parent_swap_after_review_never_deletes_external_model(tmp_path):
    root = project(tmp_path)
    files = DbtFiles(root)
    path = 'models/sub/base.sql'
    put(root, path, 'original')
    plan = plan_model_delete(files, path)
    parent = root / 'models/sub'
    outside = tmp_path / 'outside'
    parent.rename(outside)  # The reviewed inode and bytes now live outside the project.
    if os.name == 'nt':
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(parent), str(outside)], check=True, capture_output=True)
    else:
        parent.symlink_to(outside, target_is_directory=True)
    assert path not in deletable_models(files)
    with pytest.raises(DbtError):
        apply_model_delete(files, plan)
    assert (outside / 'base.sql').read_bytes() == b'original'


def test_unrelated_tree_and_late_siblings_do_not_block_known_path(tmp_path, monkeypatch):
    root = project(tmp_path)
    source = put(root, 'models/base.sql', 'select 1')
    for i in range(8):
        put(root, f'unrelated/note{i}.md', '# note')
    monkeypatch.setattr('datapug.dbt_files._TREE_LIMIT', 5)
    files = DbtFiles(root)
    assert deletable_models(files) == ('models/base.sql',)
    plan = plan_model_delete(files, 'models/base.sql')
    for i in range(8):
        put(root, f'models/other{i}.sql', 'select 2')
    apply_model_delete(files, plan)
    assert not source.exists()
    assert (root / 'models/other7.sql').read_bytes() == b'select 2'


def test_same_text_replacement_at_capture_is_restored(tmp_path, monkeypatch):
    root = project(tmp_path)
    source = put(root, 'models/base.sql', 'select 1')
    replacement = put(root, 'replacement', 'select 1')
    identity = replacement.stat()
    files = DbtFiles(root)
    plan = plan_model_delete(files, 'models/base.sql')
    rename = Path.rename

    def swap_before_capture(path, destination):
        if path == source:
            replacement.replace(source)
        return rename(path, destination)

    monkeypatch.setattr(Path, 'rename', swap_before_capture)
    with pytest.raises(DbtError):
        apply_model_delete(files, plan)
    assert os.path.samestat(identity, source.stat())
    assert source.read_bytes() == b'select 1'
    assert not list(root.rglob('.datapug-*'))


def test_delete_empty_and_nested_empty_folder(tmp_path):
    root = project(tmp_path, model_path='transforms/core')
    keep = put(root, 'transforms/core/keep.sql', 'select 1\n')
    empty = root / 'transforms/core/oops'
    nested = empty / 'sub/leaf'
    nested.mkdir(parents=True)
    files = DbtFiles(root)
    assert deletable_folders(files) == ('transforms/core/oops', 'transforms/core/oops/sub', 'transforms/core/oops/sub/leaf')
    plan = plan_folder_delete(files, 'transforms/core/oops')
    assert plan.files == ()
    assert [d.path for d in plan.directories] == [
        'transforms/core/oops/sub/leaf', 'transforms/core/oops/sub', 'transforms/core/oops',
    ]
    assert empty.is_dir()
    apply_folder_delete(files, plan)
    assert not empty.exists()
    assert keep.read_bytes() == b'select 1\n'
    assert (root / 'transforms/core').is_dir()
    assert not list(root.rglob('.datapug-*'))


def test_delete_nonempty_folder_removes_only_reviewed_subtree(tmp_path):
    root = project(tmp_path, model_path='transforms/core')
    removed = {
        'transforms/core/oops/base.sql': '\ufeffselect 1\r\n',
        'transforms/core/oops/helper.py': 'def model(dbt, session):\n    return None\n',
        'transforms/core/oops/sub/schema.yml': 'models: [{name: base}]\n',
        'transforms/core/oops/sub/notes.md': '# draft\n',
        'transforms/core/oops/sub/seed.csv': 'id\n1\n',
    }
    for rel, text in removed.items():
        put(root, rel, text)
    (root / 'transforms/core/oops/empty_child').mkdir()
    siblings = {p: put(root, p, text).read_bytes() for p, text in {
        'transforms/core/consumer.sql': "select * from {{ ref('base') }}\n",
        'transforms/core/oops2/keep.sql': 'select 2\n',
    }.items()}
    siblings['dbt_project.yml'] = (root / 'dbt_project.yml').read_bytes()
    files = DbtFiles(root)
    plan = plan_folder_delete(files, 'transforms/core/oops',
                              dirty=('transforms/core/consumer.sql', 'transforms/core/oops2/keep.sql'),
                              occupied=('transforms/core/oops/base.sql', 'transforms/core/oops2/new.yml'))
    assert [f.path for f in plan.files] == sorted(removed, key=str.casefold)
    base_entry = next(f for f in plan.files if f.path == 'transforms/core/oops/base.sql')
    assert (base_entry.before.text, base_entry.before.bom) == ('select 1\r\n', True)
    apply_folder_delete(files, plan, dirty=('other/.gitignore', 'transforms/core/oops2/keep.sql'),
                        occupied=('transforms/core/oops/base.sql',))
    assert not (root / 'transforms/core/oops').exists()
    assert all((root / p).read_bytes() == data for p, data in siblings.items())
    assert not list(root.rglob('.datapug-*'))


def test_folder_picker_and_review_share_ownership_protected_and_ignore_boundaries(tmp_path):
    root = project(tmp_path, model_path='warehouse/core', extra={
        'model-paths': ['warehouse/core', 'second'],
        'docs-paths': ['docs_root'],
        'target-path': 'out/build',
    })
    put(root, '.dbtignore', 'second/obsolete/\n')
    put(root, 'warehouse/core/.gitignore', '/private/\n*.py\n!good.py\n')
    put(root, 'warehouse/core/pkg/dbt_project.yml', 'name: child\n')
    put(root, 'warehouse/core/pkg/sub/a.sql', 'select 1\n')
    put(root, 'warehouse/core/private/a.sql', 'select 1\n')
    put(root, 'warehouse/core/bad_py/bad.py', 'x = 1\n')
    put(root, 'warehouse/core/good_py/good.py', 'x = 1\n')
    put(root, 'warehouse/core/mixed/notes.txt', 'plain text\n')
    put(root, 'warehouse/core/mixed/clean/ok.sql', 'select 1\n')
    put(root, 'warehouse/core/has_hidden/.env', 'SECRET=1\n')
    put(root, 'warehouse/core/has_profile/profiles.yml', 'demo: {}\n')
    put(root, 'warehouse/core/has_fixed/packages.yml', 'packages: []\n')
    put(root, 'warehouse/core/has_excluded/__pycache__/x.sql', 'select 1\n')
    put(root, 'warehouse/core/ok/a.sql', 'select 1\n')
    put(root, 'warehouse/sibling/note.md', '# note\n')
    put(root, 'second/obsolete/old.sql', 'select 1\n')
    put(root, 'docs_root/sub/doc.md', '# doc\n')
    put(root, 'out/build/compiled.sql', 'select 1\n')
    put(root, 'out/extra/note.md', '# extra\n')
    put(root, 'checks/check.sql', 'select 1\n')
    (root / 'tests/sub').mkdir(parents=True)
    files = DbtFiles(root)
    eligible = ('checks', 'docs_root/sub', 'out/extra', 'tests/sub', 'warehouse/core/good_py',
                'warehouse/core/mixed/clean', 'warehouse/core/ok', 'warehouse/sibling')
    assert deletable_folders(files) == eligible
    excluded = ('warehouse', 'warehouse/core', 'second', 'tests', 'docs_root', 'out', 'out/build',
                'warehouse/core/pkg', 'warehouse/core/pkg/sub', 'warehouse/core/private',
                'warehouse/core/bad_py', 'warehouse/core/mixed', 'warehouse/core/has_hidden',
                'warehouse/core/has_profile', 'warehouse/core/has_fixed', 'warehouse/core/has_excluded',
                'second/obsolete')
    for folder in excluded:
        with pytest.raises(DbtError):
            plan_folder_delete(files, folder)
        assert (root / folder).is_dir()


@pytest.mark.parametrize('path', ['', '.', 'models//oops', './models/oops', 'models/oops/',
                                  'models\\oops', 'MODELS/oops', 'models/OOPS', 'models/base.sql', 'models/missing'])
def test_folder_rejects_noncanonical_root_or_nonfolder(tmp_path, path):
    root = project(tmp_path)
    put(root, 'models/base.sql', 'select 1')
    put(root, 'models/oops/a.sql', 'select 2')
    with pytest.raises(DbtError):
        plan_folder_delete(DbtFiles(root), path)
    assert (root / 'models/oops/a.sql').read_text() == 'select 2'


@pytest.mark.parametrize('page', ['models/oops/a.sql', 'models/oops/sub/b.yml', 'dbt_project.yml', '.dbtignore',
                                  '.gitignore', 'models/.gitignore', 'models/dbt_project.yml',
                                  'models/oops/.gitignore', 'models/oops/dbt_project.yml'])
def test_folder_dirty_or_stale_pages_block_review_and_apply(tmp_path, page):
    root = project(tmp_path)
    put(root, 'models/oops/a.sql', 'select 1')
    put(root, 'models/oops/sub/b.yml', 'models: []\n')
    files = DbtFiles(root)
    with pytest.raises(DbtError, match='Save or discard'):
        plan_folder_delete(files, 'models/oops', dirty=(page,))
    plan = plan_folder_delete(files, 'models/oops')
    with pytest.raises(DbtError, match='Save or discard'):
        apply_folder_delete(files, plan, dirty=(page,))
    assert (root / 'models/oops/a.sql').read_text() == 'select 1'


def test_folder_uncreated_open_page_blocks_review_and_apply(tmp_path):
    root = project(tmp_path)
    (root / 'models/oops').mkdir(parents=True)
    files = DbtFiles(root)
    with pytest.raises(DbtError, match='uncreated dbt page'):
        plan_folder_delete(files, 'models/oops', occupied=('models/oops/schema.yml',))
    plan = plan_folder_delete(files, 'models/oops')
    with pytest.raises(DbtError, match='uncreated dbt page'):
        apply_folder_delete(files, plan, occupied=('models/oops/schema.yml',))
    assert (root / 'models/oops').is_dir()


@pytest.mark.parametrize('mutation', ['edit-same-size', 'replace-inode', 'add-file', 'add-subdir', 'remove-file'])
def test_folder_review_binds_exact_contents_and_identities(tmp_path, mutation):
    root = project(tmp_path)
    source = put(root, 'models/oops/a.sql', 'select 1')
    files = DbtFiles(root)
    plan = plan_folder_delete(files, 'models/oops')
    info = source.stat()
    if mutation == 'edit-same-size':
        source.write_bytes(b'select 2')
        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
    elif mutation == 'replace-inode':
        put(root, 'replacement', 'select 1').replace(source)
        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
    elif mutation == 'add-file':
        put(root, 'models/oops/extra.sql', 'select 3')
    elif mutation == 'add-subdir':
        (root / 'models/oops/new_sub').mkdir()
    else:
        source.unlink()
    with pytest.raises(DbtError):
        apply_folder_delete(files, plan)
    assert (root / 'models/oops').is_dir()
    if mutation == 'edit-same-size':
        assert source.read_bytes() == b'select 2'
    elif mutation == 'add-file':
        assert (root / 'models/oops/extra.sql').read_bytes() == b'select 3'
    assert not list(root.rglob('.datapug-*'))


def test_folder_review_not_transferable_to_another_project(tmp_path):
    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    left, right = project(first), project(second)
    for root in (left, right):
        put(root, 'models/oops/a.sql', 'select 1')
    plan = plan_folder_delete(DbtFiles(left), 'models/oops')
    with pytest.raises(DbtError, match='another dbt project'):
        apply_folder_delete(DbtFiles(right), plan)
    assert all((root / 'models/oops/a.sql').is_file() for root in (left, right))


@pytest.mark.parametrize(('control', 'text'), [('models/.gitignore', 'oops/\n'), ('.dbtignore', 'models/oops/\n'),
                                               ('dbt_project.yml', 'name: demo\nmodel-paths: [models/oops]\n'),
                                               ('models/dbt_project.yml', 'name: nested\n')])
@pytest.mark.parametrize('late', [False, True])
def test_folder_policy_changed_since_review_rolls_back_cleanly(tmp_path, monkeypatch, control, text, late):
    import datapug.dbt_delete as delete_mod

    root = project(tmp_path)
    source = put(root, 'models/oops/a.sql', '\ufeffselect 1\r\n')
    files = DbtFiles(root)
    plan = plan_folder_delete(files, 'models/oops')
    if late:
        capture = delete_mod._capture_folder

        def capture_then_change(*args, **kwargs):
            result = capture(*args, **kwargs)
            put(root, control, text)
            return result

        monkeypatch.setattr(delete_mod, '_capture_folder', capture_then_change)
    else:
        put(root, control, text)
    with pytest.raises(DbtError):
        apply_folder_delete(files, plan)
    assert source.read_bytes() == b'\xef\xbb\xbfselect 1\r\n'
    assert (root / control).read_text() == text
    assert not list(root.rglob('.datapug-*'))


def test_folder_recreated_after_capture_is_never_overwritten_on_rollback(tmp_path, monkeypatch):
    import datapug.dbt_delete as delete_mod

    root = project(tmp_path)
    put(root, 'models/oops/a.sql', 'original')
    files = DbtFiles(root)
    plan = plan_folder_delete(files, 'models/oops')
    capture = delete_mod._capture_folder

    def capture_then_recreate(*args, **kwargs):
        result = capture(*args, **kwargs)
        put(root, 'models/oops/a.sql', 'external save')
        return result

    monkeypatch.setattr(delete_mod, '_capture_folder', capture_then_recreate)
    with pytest.raises(DbtError) as error:
        apply_folder_delete(files, plan)
    assert (root / 'models/oops/a.sql').read_bytes() == b'external save'
    retained, = root.rglob('captured')
    assert retained.relative_to(root).as_posix() in str(error.value)
    assert (retained / 'a.sql').read_bytes() == b'original'


def test_folder_linked_parent_swap_after_review_never_deletes_external_files(tmp_path):
    root = project(tmp_path)
    files = DbtFiles(root)
    put(root, 'models/sub/oops/base.sql', 'original')
    plan = plan_folder_delete(files, 'models/sub/oops')
    parent = root / 'models/sub'
    outside = tmp_path / 'outside'
    parent.rename(outside)
    if os.name == 'nt':
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(parent), str(outside)], check=True, capture_output=True)
    else:
        parent.symlink_to(outside, target_is_directory=True)
    assert 'models/sub/oops' not in deletable_folders(files)
    with pytest.raises(DbtError):
        apply_folder_delete(files, plan)
    assert (outside / 'oops/base.sql').read_bytes() == b'original'


def test_folder_swap_at_capture_is_restored(tmp_path, monkeypatch):
    root = project(tmp_path)
    folder = root / 'models/oops'
    source = put(root, 'models/oops/a.sql', 'select 1')
    replacement = put(root, 'replacement', 'select 1')
    identity = replacement.stat()
    files = DbtFiles(root)
    plan = plan_folder_delete(files, 'models/oops')
    rename = Path.rename

    def swap_before_capture(path, destination):
        if path == folder:
            replacement.replace(source)
        return rename(path, destination)

    monkeypatch.setattr(Path, 'rename', swap_before_capture)
    with pytest.raises(DbtError):
        apply_folder_delete(files, plan)
    assert os.path.samestat(identity, source.stat())
    assert source.read_bytes() == b'select 1'
    assert not list(root.rglob('.datapug-*'))


def test_folder_entry_limit_blocks_oversized_folder(tmp_path, monkeypatch):
    root = project(tmp_path)
    for i in range(4):
        put(root, f'models/big/m{i}.sql', 'select 1\n')
    put(root, 'models/small/ok.sql', 'select 1\n')
    monkeypatch.setattr('datapug.dbt_delete._FOLDER_ENTRY_LIMIT', 3)
    files = DbtFiles(root)
    assert deletable_folders(files) == ('models/small',)
    with pytest.raises(DbtError, match='safety limit'):
        plan_folder_delete(files, 'models/big')
    assert (root / 'models/big/m3.sql').is_file()
