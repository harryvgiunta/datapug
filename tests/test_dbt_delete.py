"""One reviewed local source may disappear; other files and concurrent saves must survive."""
import os
from pathlib import Path
import subprocess

import pytest

from datapug.dbt import DbtError
from datapug.dbt_delete import apply_model_delete, deletable_models, plan_model_delete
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
