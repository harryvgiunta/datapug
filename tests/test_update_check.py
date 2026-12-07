"""Exercise discovery against disposable installs; no test contacts GitHub."""

import asyncio
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Thread
from time import monotonic

import pytest

from datapug import update_check as check, upgrade, upgrade_checkout


ORIGIN = 'https://github.com/harryvgiunta/datapug.git'
OLD, NEW = '1' * 40, '2' * 40


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv('UV_OFFLINE', raising=False)
    monkeypatch.setattr(check, 'HTTPSConnection', lambda *a, **kw: pytest.fail('unexpected network access'))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    git = shutil.which('git')
    if not git:
        pytest.skip('Git required')
    monkeypatch.setattr(upgrade, 'path_executable', lambda name: git if name == 'git' else 'uv')


@pytest.fixture
def github(monkeypatch):
    responses = {'': {'default_branch': 'main'},
                 '/branches?per_page=100&page=1': [{'name': b, 'commit': {'sha': NEW}} for b in ('main', 'dev')],
                 '/tags?per_page=100&page=1': [],
                 f'/commits?sha={NEW}&per_page=100&page=1': [{'sha': NEW, 'parents': [{'sha': OLD}]}]}
    requests = []

    def get(path, deadline):
        requests.append(path)
        assert path in responses, f'unexpected request: {path}'
        return responses[path]

    monkeypatch.setattr(check, '_json', get)
    return responses, requests


def _receipt(tmp_path, monkeypatch, requirement):
    prefix = tmp_path / 'tools' / 'datapug'
    scripts = prefix / ('Scripts' if os.name == 'nt' else 'bin')
    scripts.mkdir(parents=True)
    exe = 'datapug.exe' if os.name == 'nt' else 'datapug'
    (scripts / exe).write_bytes(b'datapug launcher')
    target = tmp_path / exe
    os.link(scripts / exe, target)
    receipt = prefix / 'uv-receipt.toml'
    receipt.write_text(f'[tool]\nrequirements = [{{name="datapug", {requirement}}}]\n'
                       f'entrypoints = [{{name="datapug", install-path={json.dumps(str(target))}}}]\n', encoding='utf-8')
    purelib = prefix / 'site-packages'
    monkeypatch.setattr(upgrade.sysconfig, 'get_path', lambda key: str(scripts if key == 'scripts' else purelib))
    monkeypatch.setattr(sys, 'prefix', str(prefix))
    return prefix, purelib, receipt


@pytest.fixture
def git_tool(tmp_path, monkeypatch):
    def install(query='', ref=None, *, origin=ORIGIN, commit=OLD, metadata_origin=ORIGIN):
        prefix, purelib, receipt = _receipt(tmp_path, monkeypatch, f'git={json.dumps(origin + query)}')
        package = purelib / 'datapug'
        package.mkdir(parents=True)
        (package / 'upgrade.py').touch()
        monkeypatch.setattr(upgrade, '__file__', str(package / 'upgrade.py'))
        monkeypatch.setattr(upgrade_checkout, '__file__', str(package / 'upgrade_checkout.py'))
        dist = purelib / 'datapug-0.1.0.dist-info'
        dist.mkdir()
        vcs = {'vcs': 'git', 'commit_id': commit}
        if ref is not None:
            vcs['requested_revision'] = ref
        direct = dist / 'direct_url.json'
        direct.write_text(json.dumps({'url': metadata_origin, 'vcs_info': vcs}), encoding='utf-8')
        return prefix, receipt, direct
    return install


@pytest.mark.parametrize(('query', 'ref'), [('', None), ('?rev=dev', 'dev'), ('?branch=dev', 'dev')])
def test_owned_git_tool_tracks_branch_without_version_change(github, git_tool, query, ref):
    responses, calls = github
    _, _, direct = git_tool(query, ref)
    token = check._probe()
    assert token and re.fullmatch('[0-9a-f]{64}', token)
    assert check._probe() == token
    assert ('' in calls) == (ref is None)
    assert not any(OLD in path or 'dev' in path for path in calls)
    data = json.loads(direct.read_bytes())
    data['vcs_info']['commit_id'] = NEW
    direct.write_text(json.dumps(data), encoding='utf-8')
    assert check._probe() is None
    # Locally installed fixed-version metadata alone cannot prove ancestry after a force push.
    data['vcs_info']['commit_id'] = '3' * 40
    direct.write_text(json.dumps(data), encoding='utf-8')
    assert check._probe() is None
    responses[f'/commits?sha={NEW}&per_page=100&page=1'][0]['parents'].append({'sha': '3' * 40})
    assert check._probe() not in (None, token)


@pytest.mark.parametrize(('query', 'ref', 'origin', 'metadata'), [
    ('?tag=v1', 'v1', ORIGIN, ORIGIN), ('?rev=' + OLD, OLD, ORIGIN, ORIGIN),
    ('?rev=abcdef', 'abcdef', ORIGIN, ORIGIN), ('#' + OLD, None, ORIGIN, ORIGIN),
    ('?branch=dev&rev=dev', 'dev', ORIGIN, ORIGIN), ('?rev=main', 'dev', ORIGIN, ORIGIN),
    ('?rev=refs%2Ftags%2Fv1', 'refs/tags/v1', ORIGIN, ORIGIN),
    ('', None, ORIGIN + '.invalid', ORIGIN), ('', None, ORIGIN, 'https://secret@example.invalid/DataPug'),
])
def test_unsupported_git_provenance_does_not_reach_network(git_tool, query, ref, origin, metadata, capsys):
    git_tool(query, ref, origin=origin, metadata_origin=metadata)
    assert check._probe() is None
    assert capsys.readouterr() == ('', '')


def test_git_tool_ref_ambiguity_and_token_retargeting(git_tool, github):
    responses, _ = github
    _, receipt, direct = git_tool('?rev=dev', 'dev')
    token = check._probe()
    assert token is not None
    tags = responses['/tags?per_page=100&page=1']
    tags.append({'name': 'dev'})
    assert check._probe() is None
    tags.clear()
    receipt.write_text(receipt.read_text().replace('?rev=dev', '?rev=main'), encoding='utf-8')
    direct.write_text(direct.read_text().replace('"dev"', '"main"'), encoding='utf-8')
    new_channel = check._probe()
    assert new_channel not in (None, token)
    tip = '4' * 40
    responses['/branches?per_page=100&page=1'][0]['commit']['sha'] = tip
    responses[f'/commits?sha={tip}&per_page=100&page=1'] = [{'sha': tip, 'parents': [{'sha': OLD}]}]
    assert check._probe() not in (None, token, new_channel)


@pytest.fixture
def checkout(repo, tmp_path, monkeypatch):
    root, git = repo
    package = root / 'datapug'
    package.mkdir()
    marker = package / 'upgrade_checkout.py'
    marker.touch()
    monkeypatch.setattr(upgrade_checkout, '__file__', str(marker))
    (root / 'pyproject.toml').write_text('[project]\nname="datapug"\nversion="0.1"\n', encoding='utf-8')
    (root / '.gitignore').write_text('.venv/\n', encoding='utf-8')
    git('add', '.')
    git('commit', '-qm', 'installed')
    initial = git('rev-parse', 'HEAD').decode().strip()
    git('remote', 'add', 'tracked', ORIGIN)
    git('update-ref', 'refs/remotes/tracked/dev', initial)
    git('branch', '--set-upstream-to=tracked/dev')
    prefix = root / '.venv'
    prefix.mkdir()
    (prefix / 'pyvenv.cfg').write_text('uv = 0.11\n', encoding='utf-8')
    monkeypatch.setattr(sys, 'prefix', str(prefix))
    caller = tmp_path / 'unrelated secret dbt project'
    caller.mkdir()
    git('init', '-q', cwd=caller)
    monkeypatch.chdir(caller)
    monkeypatch.setenv('GIT_DIR', str(caller / '.git'))
    return root, git, initial


def test_owned_checkout_and_editable_use_configured_upstream(checkout, github, tmp_path, monkeypatch):
    root, git, initial = checkout
    responses, calls = github
    responses['/branches?per_page=100&page=1'][0]['commit']['sha'] = initial
    responses[f'/commits?sha={NEW}&per_page=100&page=1'][0]['parents'] = [{'sha': initial}]
    index = root / '.git' / 'index'
    before = (index.stat().st_mtime_ns, index.read_bytes())
    token = check._probe()
    assert token and check._probe() == token
    _receipt(tmp_path, monkeypatch, f'editable={json.dumps(str(root))}')
    assert check._probe() not in (None, token)
    assert before == (index.stat().st_mtime_ns, index.read_bytes())
    assert git('rev-parse', 'HEAD').decode().strip() == initial
    assert '' not in calls and not any(initial in path or 'dev' in path for path in calls)


@pytest.mark.parametrize('state', ['dirty', 'untracked', 'ahead', 'diverged', 'detached', 'no-upstream',
                                   'foreign', 'rewritten', 'multiple-merges', 'foreign-venv',
                                   'assume-unchanged', 'skip-worktree', 'remote-helper'])
def test_unsafe_checkout_does_not_contact_any_remote(checkout, state, monkeypatch, tmp_path):
    root, git, initial = checkout
    if state == 'dirty':
        (root / 'pyproject.toml').write_text('[project]\nname="datapug"\nversion="0.2"\n')
    elif state in ('assume-unchanged', 'skip-worktree'):
        git('update-index', '--' + state, 'datapug/upgrade_checkout.py')
        (root / 'datapug' / 'upgrade_checkout.py').write_text('# unpublished edit\n')
    elif state == 'untracked':
        (root / 'private.sql').touch()
    elif state in ('ahead', 'diverged'):
        git('commit', '--allow-empty', '-qm', 'local only')
        if state == 'diverged':
            tree = git('rev-parse', 'HEAD^{tree}').decode().strip()
            other = git('commit-tree', tree, '-p', initial, '-m', 'remote only').decode().strip()
            git('update-ref', 'refs/remotes/tracked/dev', other)
    elif state == 'detached':
        git('switch', '--detach')
    elif state == 'no-upstream':
        git('branch', '--unset-upstream')
    elif state == 'foreign':
        git('remote', 'set-url', 'tracked', 'https://secret@example.invalid/datapug')
    elif state == 'rewritten':
        git('config', 'url.file:///private.insteadOf', ORIGIN)
    elif state == 'remote-helper':
        git('config', 'remote.tracked.vcs', 'private-helper')
    elif state == 'multiple-merges':
        git('config', '--add', 'branch.trunk.merge', 'refs/heads/other')
    else:
        monkeypatch.setattr(sys, 'prefix', str(tmp_path))
    assert check._probe() is None


@pytest.mark.parametrize('state', ['offline', 'redirect', 'unavailable', 'too-large', 'malformed'])
def test_http_failures_are_quiet_and_bounded(git_tool, monkeypatch, capsys, state):
    git_tool()
    requests = []
    size = check._MAX_RESPONSE + 1

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append((self.path, self.headers.get('Authorization')))
            self.send_response({'redirect': 302, 'unavailable': 503}.get(state, 200))
            if state == 'redirect':
                self.send_header('Location', '/private')
            self.end_headers()
            if state == 'too-large':
                # Valid JSON with a valid branch; only the response bound rejects it.
                body = b'{"default_branch":"main"}'.ljust(size)
                self.wfile.write(body)
            elif state == 'malformed':
                self.wfile.write(b'{private error')

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        def connect(host, timeout):
            assert host == 'api.github.com' and 0 < timeout <= check._SECONDS
            if state == 'offline':
                raise OSError('private details')
            return HTTPConnection('127.0.0.1', server.server_port, timeout=timeout)
        monkeypatch.setattr(check, 'HTTPSConnection', connect)
        if state == 'offline':
            assert check._probe() is None
        else:
            server.timeout = 2
            worker = Thread(target=server.handle_request)
            worker.start()
            try:
                assert check._probe() is None
            finally:
                worker.join(3)
            assert requests == [('/repos/harryvgiunta/datapug', None)]
    assert capsys.readouterr() == ('', '')


@pytest.mark.parametrize('setting', ['1', 'TRUE', 'yes', 'on'])
def test_uv_offline_does_not_start_probe(monkeypatch, setting):
    monkeypatch.setenv('UV_OFFLINE', setting)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', lambda *a, **kw: pytest.fail('started an offline probe'))
    assert asyncio.run(check.available_update()) is None


def test_wall_clock_bound_even_for_stalled_probe(tmp_path, monkeypatch, capsys):
    script = tmp_path / 'stalled.py'
    script.write_text('import time\ntime.sleep(30)\n', encoding='utf-8')
    monkeypatch.setattr(check, '__file__', str(script))
    monkeypatch.setattr(check, '_SECONDS', 0.25)
    start = monotonic()
    assert asyncio.run(check.available_update()) is None
    assert monotonic() - start < 3
    assert capsys.readouterr() == ('', '')


def test_cancelling_live_probe_reaps_helper_before_returning(tmp_path, monkeypatch):
    script = tmp_path / 'stalled.py'
    script.write_text('import time\ntime.sleep(30)\n', encoding='utf-8')
    monkeypatch.setattr(check, '__file__', str(script))
    spawn = asyncio.create_subprocess_exec

    async def exercise():
        started = asyncio.get_running_loop().create_future()

        async def observe(*args, **kwargs):
            child = await spawn(*args, **kwargs)
            started.set_result(child)
            return child

        monkeypatch.setattr(asyncio, 'create_subprocess_exec', observe)
        task = asyncio.create_task(check.available_update())
        child = await asyncio.wait_for(started, 3)
        try:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            assert child.returncode not in (None, 0)
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()

    asyncio.run(exercise())


def test_isolated_launcher_checks_actual_uv_dev_receipt(tmp_path, repo, github):
    uv = shutil.which('uv')
    if not uv:
        pytest.skip('uv required')
    root, git = repo
    package = root / 'datapug'
    package.mkdir()
    for name in ('__init__.py', 'update_check.py', 'upgrade.py', 'upgrade_checkout.py'):
        shutil.copyfile(Path(check.__file__).with_name(name), package / name)
    (package / 'console.py').write_text('import asyncio\nfrom datapug.update_check import available_update\n'
                                        'def main(): print(asyncio.run(available_update()))\n', encoding='utf-8')
    (root / 'pyproject.toml').write_text('[project]\nname="datapug"\nversion="0.1"\n'
                                        '[project.scripts]\ndatapug="datapug.console:main"\n'
                                        '[build-system]\nrequires=["uv_build"]\nbuild-backend="uv_build"\n'
                                        '[tool.uv.build-backend]\nmodule-root=""\n', encoding='utf-8')
    git('add', '.')
    git('commit', '-qm', 'installed')
    git('switch', '-qc', 'dev')
    installed = git('rev-parse', 'HEAD').decode().strip()
    config = tmp_path / 'gitconfig'
    config.write_text(f'[url "{root.as_uri()}"]\n\tinsteadOf = {ORIGIN}\n', encoding='utf-8')
    env = {k: v for k, v in os.environ.items() if not k.startswith(('UV_', 'GIT_', 'PIP_', 'PYTHON'))}
    env.pop('VIRTUAL_ENV', None)
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=str(config), GIT_ALLOW_PROTOCOL='file',
               GIT_TERMINAL_PROMPT='0', UV_NO_INDEX='1', UV_NO_CONFIG='1', UV_PYTHON_DOWNLOADS='never',
               UV_NO_GITHUB_FAST_PATH='1',
               UV_CACHE_DIR=str(tmp_path / 'cache'), UV_TOOL_DIR=str(tmp_path / 'tools'),
               UV_TOOL_BIN_DIR=str(tmp_path / 'bin'))

    def run(*args):
        result = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    run(uv, '--offline', 'tool', 'install', '--python', sys.executable, 'git+' + ORIGIN + '@dev')
    env['GIT_CONFIG_GLOBAL'] = os.devnull  # The check must now see the exact official URL.
    git('commit', '--allow-empty', '-qm', 'newer commit, unchanged package version')
    tip = git('rev-parse', 'HEAD').decode().strip()
    prefix = tmp_path / 'tools' / 'datapug'
    python = prefix / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    site = Path(run(python, '-I', '-c', 'import sysconfig; print(sysconfig.get_path("purelib"))'))
    responses, _ = github
    responses['/branches?per_page=100&page=1'] = [{'name': 'dev', 'commit': {'sha': tip}}]
    responses[f'/commits?sha={tip}&per_page=100&page=1'] = [{'sha': tip, 'parents': [{'sha': installed}]}]
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append(self.path)
            data = responses.get(self.path.removeprefix('/repos/harryvgiunta/datapug'))
            self.send_response(404 if data is None else 200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        # -I deliberately ignores PYTHONPATH. Only this disposable tool's stdlib HTTP
        # transport is redirected; receipt, package, launcher and Git checks all run.
        (site / 'sitecustomize.py').write_text(
            'import http.client\n'
            'def loopback(host, timeout):\n'
            '    assert host == "api.github.com"\n'
            f'    return http.client.HTTPConnection("127.0.0.1", {server.server_port}, timeout=timeout)\n'
            'http.client.HTTPSConnection = loopback\n', encoding='utf-8')
        run(python, '-I', '-c', 'import http.client; assert http.client.HTTPSConnection.__module__ == "sitecustomize"')
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
        worker.start()
        try:
            launcher = tmp_path / 'bin' / ('datapug.exe' if os.name == 'nt' else 'datapug')
            token = run(launcher)
            assert re.fullmatch('[0-9a-f]{64}', token), requests
            env['UV_OFFLINE'] = 'yes'
            count = len(requests)
            assert run(launcher) == 'None' and len(requests) == count
        finally:
            server.shutdown()
            worker.join()
    assert requests and all(installed not in path for path in requests)
