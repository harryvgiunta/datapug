"""Upgrade only the running install, using disposable Git sources and uv environments."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from datapug import upgrade as updater


_BACKEND = '''
[build-system]
requires = ["uv_build"]
build-backend = "uv_build"

[tool.uv.build-backend]
module-root = ""
'''


def _scripts(prefix):
    return prefix / ('Scripts' if os.name == 'nt' else 'bin')


def _exe(name):
    return name + ('.exe' if os.name == 'nt' else '')


def _run(*args, cwd, env, check=True):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
    if check:
        assert result.returncode == 0, result.stdout + result.stderr
    return result


@pytest.mark.parametrize('mode', ['git', 'branch', 'editable', 'checkout'])
def test_console_upgrade_updates_code_and_dependencies_of_owned_install(tmp_path, repo, mode):
    uv = shutil.which('uv')
    if uv is None:
        pytest.skip('uv is not installed')
    upstream, git = repo
    wheels = tmp_path / 'wheels'
    wheels.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(('UV_', 'GIT_', 'PIP_', 'PYTHON'))}
    env.update(UV_NO_INDEX='1', UV_FIND_LINKS=str(wheels), UV_CACHE_DIR=str(tmp_path / 'cache'),
               UV_PYTHON_DOWNLOADS='never', UV_TOOL_DIR=str(tmp_path / 'tools'),
               UV_TOOL_BIN_DIR=str(tmp_path / 'bin'), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=str(tmp_path / 'gitconfig'),
               GIT_ALLOW_PROTOCOL='file', GIT_TERMINAL_PROMPT='0', UV_NO_CONFIG='1')
    env.pop('VIRTUAL_ENV', None)
    # Keep the documented Git URL shape, with a local-only transport on every platform.
    origin = 'https://datapug.invalid/datapug.git'
    _run('git', 'config', '--global', f'url.{upstream.as_uri()}.insteadOf', origin, cwd=tmp_path, env=env)
    dependency = tmp_path / 'dep'
    (dependency / 'pug_probe').mkdir(parents=True)
    (dependency / 'pug_probe' / '__init__.py').write_text("VALUE = 'installed'\n", encoding='utf-8')
    (dependency / 'pyproject.toml').write_text('[project]\nname="pug-probe"\nversion="1"\n' + _BACKEND,
                                             encoding='utf-8')
    _run(uv, 'build', '--wheel', '--out-dir', wheels, cwd=dependency, env=env)

    package = upstream / 'datapug'
    package.mkdir()
    source = Path(updater.__file__).parent
    for name in ('__init__.py', 'cli.py', 'upgrade.py', 'upgrade_checkout.py'):
        shutil.copyfile(source / name, package / name)
    manifest = ('[project]\nname="datapug"\nversion="0.1"\nrequires-python=">=3.13"\n'
                'dependencies=DEPENDS\n[project.scripts]\ndatapug="datapug.cli:main"\n' + _BACKEND)

    def publish(deps, marker):
        (upstream / 'pyproject.toml').write_text(manifest.replace('DEPENDS', json.dumps(deps)), encoding='utf-8')
        (package / 'marker.py').write_text(f'VALUE = {marker!r}\n', encoding='utf-8')
        _run(uv, 'lock', '--python', sys.executable, cwd=upstream, env=env)
        git('add', '.')
        git('commit', '-qm', marker)

    (upstream / '.gitignore').write_text('.venv/\n__pycache__/\n', encoding='utf-8')
    publish([], 'old')
    if mode == 'branch':
        git('branch', 'dev')
    checkout = tmp_path / 'checkout with spaces'
    _run('git', 'clone', str(upstream), str(checkout), cwd=tmp_path, env=env)
    tool = Path(env['UV_TOOL_DIR']) / 'datapug'
    second = tmp_path / 'second'
    other = dict(env, UV_TOOL_DIR=str(second / 'tools'), UV_TOOL_BIN_DIR=str(second / 'bin'))
    url = 'git+' + origin + ('@dev' if mode == 'branch' else '')
    if mode == 'checkout':
        _run(uv, 'sync', '--locked', '--python', sys.executable, cwd=checkout, env=env)
        launcher = _scripts(checkout / '.venv') / _exe('datapug')
    else:
        requirement = ['--editable', str(checkout)] if mode == 'editable' else [url]
        _run(uv, 'tool', 'install', '--python', sys.executable, *requirement, cwd=tmp_path, env=env)
        launcher = Path(env['UV_TOOL_BIN_DIR']) / _exe('datapug')
    _run(uv, 'tool', 'install', '--python', sys.executable, url, cwd=tmp_path, env=other)
    if mode == 'branch':
        git('switch', 'dev')
    publish(['pug-probe==1'], 'new code')
    if mode == 'branch':
        git('switch', 'trunk')

    unrelated = tmp_path / 'dbt project'
    unrelated.mkdir()
    (unrelated / 'uv.toml').write_text('invalid toml!', encoding='utf-8')
    poison = dict(other, UV_PROJECT=str(unrelated), UV_PROJECT_ENVIRONMENT=str(unrelated / '.venv'),
                  UV_WORKING_DIR=str(unrelated), VIRTUAL_ENV=str(unrelated / '.venv'))
    poison.pop('UV_NO_CONFIG')
    _run(launcher, 'upgrade', cwd=unrelated, env=poison)
    _run(launcher, 'upgrade', cwd=unrelated, env=poison)  # Already current: the launcher must remain usable.
    assert _run(launcher, '--version', cwd=unrelated, env=env).stdout.strip() == 'DataPug 0.1'
    assert not (unrelated / '.venv').exists()
    assert not (unrelated / 'uv.lock').exists()

    def marker(prefix, probe=False):
        code = 'from datapug.marker import VALUE; print(VALUE)'
        if probe:
            code += '; from pug_probe import VALUE; print(VALUE)'
        return _run(_scripts(prefix) / _exe('python'), '-I', '-c', code, cwd=unrelated, env=env).stdout.splitlines()

    assert marker(second / 'tools' / 'datapug') == ['old']
    if mode != 'checkout':
        assert marker(tool, probe=True) == ['new code', 'installed']
    if mode == 'checkout':
        assert marker(checkout / '.venv', probe=True) == ['new code', 'installed']
    elif mode == 'editable':
        assert not (checkout / '.venv').exists()
    else:
        assert git('rev-parse', 'HEAD', cwd=checkout) != git('rev-parse', 'dev' if mode == 'branch' else 'HEAD')

    if mode == 'git':
        upstream.rename(tmp_path / 'unavailable-origin')
        offline_source = dict(poison, UV_CACHE_DIR=str(tmp_path / 'empty-cache'))
        assert _run(launcher, 'upgrade', cwd=unrelated, env=offline_source, check=False).returncode != 0
        assert _run(launcher, '--version', cwd=unrelated, env=env).stdout.strip() == 'DataPug 0.1'
        assert marker(tool, probe=True) == ['new code', 'installed']


def test_missing_manager_does_not_pull(monkeypatch, capsys):
    monkeypatch.setattr(updater, 'path_executable', lambda _: None)
    monkeypatch.setattr(updater, 'pull_checkout', lambda _: pytest.fail('pulled without uv'))
    assert updater.upgrade() != 0
    assert 'Install uv' in capsys.readouterr().err


@pytest.mark.parametrize('source', ['wheel', 'wrong-editable', 'unmanaged', 'invalid'])
def test_unsupported_install_never_falls_back_or_discloses_receipt(tmp_path, monkeypatch, capsys, source):
    prefix = tmp_path / 'datapug'
    prefix.mkdir()
    root = tmp_path / 'checkout' if source == 'wrong-editable' else None
    if source != 'unmanaged':
        requirement = ('editable = ' + json.dumps((tmp_path / 'secret-content').as_posix())
                       if root else 'url = "https://host.invalid/secret-content.whl"')
        receipt = '[tool]\nrequirements = [{name="datapug",' + requirement + '}]'
        (prefix / 'uv-receipt.toml').write_text(receipt if source != 'invalid' else 'secret-content = [',
                                               encoding='utf-8')
    monkeypatch.setattr(sys, 'prefix', str(prefix))
    monkeypatch.setattr(updater, 'checkout_root', lambda: root)
    monkeypatch.setattr(updater, 'path_executable', lambda _: 'uv')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('ran an installer for an unsupported source'))
    assert updater.upgrade() != 0
    error = capsys.readouterr().err
    assert error and 'secret-content' not in error
    if source == 'wheel':
        assert 'GitHub Releases' in error


def test_foreign_package_hardlink_is_not_ownership(tmp_path, monkeypatch, capsys):
    prefix = tmp_path / 'tools' / 'datapug'
    purelib = prefix / 'lib'
    (purelib / 'datapug').mkdir(parents=True)
    installed = purelib / 'datapug' / 'upgrade.py'
    installed.touch()
    foreign = tmp_path / 'other-upgrade.py'
    os.link(installed, foreign)
    (prefix / 'uv-receipt.toml').write_text('[tool]\nrequirements=[{name="datapug",git="file:///repo"}]',
                                           encoding='utf-8')
    monkeypatch.setattr(updater, '__file__', str(foreign))
    monkeypatch.setattr(sys, 'prefix', str(prefix))
    monkeypatch.setattr(updater.sysconfig, 'get_path', lambda _: str(purelib))
    monkeypatch.setattr(updater, 'checkout_root', lambda: None)
    monkeypatch.setattr(updater, 'path_executable', lambda _: 'uv')
    assert updater.upgrade() != 0
    assert 'does not match' in capsys.readouterr().err


def test_replaced_tool_launcher_is_not_overwritten(tmp_path, monkeypatch, capsys):
    prefix = tmp_path / 'tools' / 'datapug'
    scripts = _scripts(prefix)
    scripts.mkdir(parents=True)
    exe = _exe('datapug')
    (scripts / exe).write_bytes(b'original launcher')
    target = tmp_path / exe
    target.write_bytes(b'another environment')
    root = tmp_path / 'checkout'
    receipt = (f'[tool]\nrequirements = [{{name="datapug", editable={json.dumps(root.as_posix())}}}]\n'
               f'entrypoints = [{{name="{exe}", install-path={json.dumps(target.as_posix())}}}]')
    (prefix / 'uv-receipt.toml').write_text(receipt, encoding='utf-8')
    monkeypatch.setattr(sys, 'prefix', str(prefix))
    monkeypatch.setattr(updater.sysconfig, 'get_path', lambda _: str(scripts))
    monkeypatch.setattr(updater, 'checkout_root', lambda: root)
    monkeypatch.setattr(updater, 'path_executable', lambda _: 'uv')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('mutated a different install'))
    assert updater.upgrade() != 0
    assert 'another installation' in capsys.readouterr().err
    assert target.read_bytes() == b'another environment'


@pytest.mark.parametrize('failure', ['pull', 'sync', 'editable-tool'])
def test_checkout_failure_propagates_without_fallback(tmp_path, monkeypatch, capsys, failure):
    root = tmp_path / 'checkout'
    root.mkdir()
    monkeypatch.setattr(updater, 'path_executable', lambda _: 'uv')
    monkeypatch.setattr(updater, 'checkout_root', lambda: root)
    if failure == 'editable-tool':
        monkeypatch.setattr(updater, '_installation', lambda *args: ({'UV_TOOL_DIR': str(tmp_path / 'tools')}, {}))
    else:
        prefix = root / '.venv'
        prefix.mkdir()
        (prefix / 'pyvenv.cfg').write_text('uv = 0.11.13\n', encoding='utf-8')
        monkeypatch.setattr(sys, 'prefix', str(prefix))
    monkeypatch.setattr(updater, 'pull_checkout', lambda _: 17 if failure == 'pull' else 0)
    calls = []

    def run(uv, verb, *args, cwd, env):
        calls.append(verb)
        if verb == 'sync':
            assert cwd == root and env['UV_PROJECT_ENVIRONMENT'] == str(root / '.venv')
        return 17 if verb == ('tool' if failure == 'editable-tool' else failure) else 0

    monkeypatch.setattr(updater, '_uv', run)
    assert updater.upgrade() == 17
    assert calls == {'pull': [], 'sync': ['sync'], 'editable-tool': ['tool']}[failure]
    error = capsys.readouterr().err
    if failure == 'sync':
        assert 'pull succeeded' in error and 'uv sync --locked' in error
    if failure == 'editable-tool':
        assert 'pull succeeded' in error and 'datapug upgrade' in error
