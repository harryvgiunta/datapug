"""Filesystem boundary tests for reviewed dbt writes. All editors use generated files."""
import os
from pathlib import Path
import stat

import pytest

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_edits import DbtDraft, save_dbt_drafts
from datapug_dbt.dbt_files import DbtFile, DbtFiles
from datapug_dbt.dbt_rename import apply_rename, plan_rename
from tests.test_dbt_exchange import project, put


def _recovery(root, error, data):
    """Recovery copies must be discoverable from the error, not just left somewhere."""
    for path in root.rglob('*'):
        if (path.is_file() and path.relative_to(root).as_posix() in str(error.value)
                and path.read_bytes() == data):
            return path
    pytest.fail(f'No reported recovery file holds {data!r}: {error.value}')


@pytest.mark.parametrize('timing', ['before_capture', 'after_capture', 'both'])
def test_editor_save_interleaved_with_capture(tmp_path, monkeypatch, timing):
    root = project(tmp_path)
    path = put(root, 'models/report.sql', '\ufeffselect 1\r\n')
    path.chmod(0o640)
    before_bytes = path.read_bytes()
    mode = stat.S_IMODE(path.stat().st_mode)
    other = put(tmp_path, 'other.sql', '\ufeffselect 2\r\n')
    other.chmod(0o750)
    other_bytes, other_mode = other.read_bytes(), stat.S_IMODE(other.stat().st_mode)
    files = DbtFiles(root)
    baseline = files.read('models/report.sql')
    rename = Path.rename

    def race(source, destination):
        if source == path and timing != 'after_capture':
            other.replace(path)
        result = rename(source, destination)
        if source == path and timing != 'before_capture':
            path.write_bytes(b'new public file')
        return result

    monkeypatch.setattr(Path, 'rename', race)
    with pytest.raises(DbtError) as error:
        files.save('models/report.sql', 'select 3\r\n', baseline.revision)
    proposed = _recovery(root, error, b'\xef\xbb\xbfselect 3\r\n')
    assert stat.S_IMODE(proposed.stat().st_mode) == mode
    if timing == 'before_capture':
        assert path.read_bytes() == other_bytes and stat.S_IMODE(path.stat().st_mode) == other_mode
    else:
        assert path.read_bytes() == b'new public file'
        saved = _recovery(root, error, before_bytes if timing == 'after_capture' else other_bytes)
        assert stat.S_IMODE(saved.stat().st_mode) == (mode if timing == 'after_capture' else other_mode)


@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('recreated', [False, True])
def test_batch_rollback_captures_actual_entry(tmp_path, monkeypatch, existing, recreated):
    root = project(tmp_path)
    files = DbtFiles(root)
    name = 'models/first.sql'
    path = root / name
    original = b'\xef\xbb\xbfselect 1\r\n'
    if existing:
        path.write_bytes(original)
        path.chmod(0o740)
        original_mode = stat.S_IMODE(path.stat().st_mode)
    before = files.read(name, missing=True)
    first = DbtDraft(name, before, 'select 2\r\n')
    last = DbtDraft('models/last.sql', DbtFile('', ''), 'select 3\n')
    external = put(tmp_path, 'new.sql', '-- external save\r\n')
    external.chmod(0o750)
    external_bytes, external_mode = external.read_bytes(), stat.S_IMODE(external.stat().st_mode)
    rolling_back = False
    link, rename = os.link, Path.rename

    def fail_last(source, destination):
        nonlocal rolling_back
        if destination == root / last.path:
            rolling_back = True
            raise PermissionError('second write refused')
        return link(source, destination)

    def save_during_rollback(source, destination):
        if rolling_back and source == path:
            external.replace(path)
            result = rename(source, destination)
            if recreated:
                path.write_bytes(b'recreated')
            return result
        return rename(source, destination)

    monkeypatch.setattr(os, 'link', fail_last)
    monkeypatch.setattr(Path, 'rename', save_during_rollback)
    with pytest.raises(DbtError, match='Rollback incomplete') as error:
        save_dbt_drafts(files, (first, last))
    assert not (root / last.path).exists()
    if recreated:
        assert path.read_bytes() == b'recreated'
        saved = _recovery(root, error, external_bytes)
    else:
        saved = path
    assert saved.read_bytes() == external_bytes and stat.S_IMODE(saved.stat().st_mode) == external_mode
    if existing:
        original_copy = _recovery(root, error, original)
        assert stat.S_IMODE(original_copy.stat().st_mode) == original_mode
    _recovery(root, error, first.text.encode('utf-8-sig' if existing else 'utf-8'))


@pytest.mark.parametrize('endpoint', ['reference', 'source'])
def test_rename_does_not_discard_external_save_or_reviewed_copy(tmp_path, monkeypatch, endpoint):
    root = project(tmp_path)
    source = put(root, 'models/base.sql', '\ufeffselect 1\r\n')
    source.chmod(0o740)
    original, mode = source.read_bytes(), stat.S_IMODE(source.stat().st_mode)
    ref = put(root, 'models/report.sql', "select * from {{ ref('base') }}\r\n")
    original_ref = ref.read_bytes()
    files = DbtFiles(root)
    plan = plan_rename(files, 'models/base.sql', 'renamed')
    target = ref if endpoint == 'reference' else source
    newer = put(tmp_path, 'external.sql', '\ufeff-- editor save\r\n')
    external = newer.read_bytes()
    rename = Path.rename

    def race(path, dest):
        if path == target:
            newer.replace(target)
        return rename(path, dest)

    monkeypatch.setattr(Path, 'rename', race)
    with pytest.raises(DbtError) as error:
        apply_rename(files, plan)
    assert target.read_bytes() == external
    if endpoint == 'source':
        assert ref.read_bytes() == original_ref
        destination = root / plan.new_path
        assert destination.read_bytes() == original and stat.S_IMODE(destination.stat().st_mode) == mode
        _recovery(root, error, original)
    else:
        assert source.read_bytes() == original and not (root / plan.new_path).exists()
        _recovery(root, error, original_ref.replace(b"'base'", b"'renamed'"))


def test_successful_save_and_rename_keep_bom_and_mode_and_remove_backups(tmp_path):
    root = project(tmp_path)
    model = put(root, 'models/base.sql', '\ufeffselect 1\r\n')
    model.chmod(0o750)
    mode = stat.S_IMODE(model.stat().st_mode)
    files = DbtFiles(root)
    files.save('models/base.sql', 'select 2\r\n', files.read('models/base.sql').revision)
    expected = b'\xef\xbb\xbfselect 2\r\n'
    assert model.read_bytes() == expected and stat.S_IMODE(model.stat().st_mode) == mode
    plan = plan_rename(files, 'models/base.sql', 'updated')
    apply_rename(files, plan)
    new = root / plan.new_path
    assert new.read_bytes() == expected and stat.S_IMODE(new.stat().st_mode) == mode
    assert not model.exists() and not list(root.rglob('.datapug-*'))


def test_missing_read_only_guard_is_not_created_and_detects_intervening_creation(tmp_path, monkeypatch):
    root = project(tmp_path)
    files = DbtFiles(root)
    guard = {'vars.yml': DbtFile('', '')}
    name = 'dbt_project.yml'
    first = DbtDraft(name, files.read(name), files.read(name).text + '# comment\n')
    saved = save_dbt_drafts(files, (first,), guards=guard)
    assert not (root / 'vars.yml').exists() and saved[name] == files.read(name)
    link = os.link
    second = DbtDraft(name, saved[name], first.text + '# next\n')

    def race(staged, dest):
        result = link(staged, dest)
        if dest == root / name and staged.name != 'captured':
            put(root, 'vars.yml', 'vars: {}\n')
        return result

    monkeypatch.setattr(os, 'link', race)
    with pytest.raises(DbtError, match='vars.yml changed'):
        save_dbt_drafts(files, (second,), guards=guard)
    assert files.read(name) == saved[name]
    assert (root / 'vars.yml').read_bytes() == b'vars: {}\n'


def test_rename_rollback_keeps_destination_replaced_at_capture(tmp_path, monkeypatch):
    root = project(tmp_path)
    source = put(root, 'models/base.sql', '\ufeffselect 1\r\n')
    original = source.read_bytes()
    files = DbtFiles(root)
    plan = plan_rename(files, 'models/base.sql', 'renamed')
    destination = root / plan.new_path
    other = put(tmp_path, 'other.sql', 'select 2\r\n')
    external = other.read_bytes()
    rename = Path.rename

    def race(path, target):
        if path == source:
            raise PermissionError('source locked')
        if path == destination:
            other.replace(destination)
        return rename(path, target)

    monkeypatch.setattr(Path, 'rename', race)
    with pytest.raises(DbtError, match='Rollback incomplete') as error:
        apply_rename(files, plan)
    assert source.read_bytes() == original and destination.read_bytes() == external
    _recovery(root, error, original)
