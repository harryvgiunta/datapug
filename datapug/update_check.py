"""Read-only startup discovery for the official GitHub installation channels."""

import asyncio
from contextlib import suppress
import hashlib
from http.client import HTTPSConnection, HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sysconfig
from time import monotonic
from urllib.parse import parse_qsl

from datapug import upgrade

_REPO = 'https://github.com/harryvgiunta/datapug'
_API = '/repos/harryvgiunta/datapug'
_SECONDS = 8
_MAX_RESPONSE = 1024 * 1024
_SHA = re.compile('[0-9a-f]{40}')


def _remaining(deadline: float) -> float:
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _json(path: str, deadline: float):
    # No proxy, credential helper, redirects, cookies, or caller-selected host.
    conn = HTTPSConnection('api.github.com', timeout=_remaining(deadline))
    try:
        conn.request('GET', _API + path, headers={'User-Agent': 'DataPug-update-check',
                                                  'Accept': 'application/vnd.github+json'})
        with conn.getresponse() as response:
            if response.status != 200:
                raise ValueError
            body = response.read(_MAX_RESPONSE + 1)
            if len(body) > _MAX_RESPONSE:
                raise ValueError
            return json.loads(body)
    finally:
        conn.close()


def _public_pages(path: str, deadline: float):
    for page in range(1, 11):
        rows = _json(f'{path}{"&" if "?" in path else "?"}per_page=100&page={page}', deadline)
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError
        yield from rows
        if len(rows) < 100:
            return
    raise ValueError  # Insufficient bounded evidence, not proof a ref/tag is absent.


def _official(url: str) -> bool:
    return url in (_REPO, _REPO + '.git')


def _git(cwd: Path, env: dict[str, str], deadline: float, *args: str, optional: bool = False) -> str:
    exe = upgrade.path_executable('git')
    if not exe:
        raise ValueError
    proc = subprocess.run([exe, '--no-optional-locks', '-c', 'core.fsmonitor=false', *args], cwd=cwd,
                          env=env, timeout=_remaining(deadline), stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if not (proc.returncode == 0 or (optional and proc.returncode == 1)):
        raise ValueError
    return os.fsdecode(proc.stdout).removesuffix('\n')


def _checkout(root: Path, env: dict[str, str], deadline: float) -> tuple[str, str, str]:
    def git(*args: str, optional: bool = False) -> str:
        return _git(root, env, deadline, f'--git-dir={root / ".git"}', *args, optional=optional)

    if Path(git('rev-parse', '--show-toplevel')).resolve() != root:
        raise ValueError
    branch = git('symbolic-ref', '--short', 'HEAD')
    remote = git('config', '--get-all', f'branch.{branch}.remote')
    merge = git('config', '--get-all', f'branch.{branch}.merge')
    if (not re.fullmatch(r'[\w][\w./-]*', remote) or not merge.startswith('refs/heads/')
            or '\n' in merge or not _official(git('config', '--get-all', f'remote.{remote}.url'))
            or not _official(git('remote', 'get-url', '--all', remote))
            or git('config', '--get-all', f'remote.{remote}.vcs', optional=True)):
        raise ValueError
    git('merge-base', '--is-ancestor', 'HEAD', '@{upstream}')
    # A sparse/assume-unchanged index can hide edits. Submodules can execute
    # their own configured helpers during status, outside the overrides below.
    entries = git('ls-files', '-v', '--stage', '-z').split('\0')
    if any(item and (not item.startswith('H ') or item.startswith('H 160000 ')) for item in entries):
        raise ValueError
    # Even read-only status can execute clean filters on modified files. Disable them
    # for this process only; a worktree requiring such a transform will appear dirty.
    filters = git('config', '--name-only', '--get-regexp', r'^filter\..*\.(clean|process|required)$', optional=True)
    overrides = [arg for key in filters.splitlines() for arg in
                 ('-c', key + ('=false' if key.endswith('.required') else '='))]
    if git(*overrides, 'status', '--porcelain=v1', '--untracked-files=normal', '--ignore-submodules=none'):
        raise ValueError
    return merge.removeprefix('refs/heads/'), git('rev-parse', '--verify', 'HEAD'), f'{branch}:{remote}'


def _tool_source(prefix: Path, requirement: dict, env: dict[str, str], deadline: float):
    if requirement.keys() != {'name', 'git'}:
        raise ValueError
    url, _, query = requirement['git'].partition('?')
    if not _official(url) or not _official(_git(prefix, env, deadline, 'ls-remote', '--get-url', url)):
        raise ValueError
    ref = None
    ambiguous = False
    if query:
        [(kind, ref)] = parse_qsl(query, strict_parsing=True, keep_blank_values=True)
        if (kind not in ('branch', 'rev') or not ref or ref.startswith(('refs/', '-')) or ref == 'HEAD'
                or re.fullmatch('[0-9a-fA-F]{4,64}', ref) or '#' in query):
            raise ValueError
        ambiguous = kind == 'rev'
    purelib = Path(sysconfig.get_path('purelib')).resolve()
    if not purelib.is_relative_to(prefix) or not Path(upgrade.__file__).resolve().is_relative_to(purelib):
        raise ValueError
    [dist] = purelib.glob('datapug-*.dist-info')
    metadata = dist / 'direct_url.json'
    if not metadata.resolve().is_relative_to(purelib):
        raise ValueError
    with metadata.open('rb') as src:
        raw = src.read(16385)
    if len(raw) > 16384:
        raise ValueError
    direct = json.loads(raw)
    vcs = direct['vcs_info']
    if (direct.keys() != {'url', 'vcs_info'} or not _official(direct['url']) or vcs['vcs'] != 'git'
            or vcs.get('requested_revision') != ref):
        raise ValueError
    return ref, vcs['commit_id'], ambiguous


def _probe(deadline: float | None = None) -> str | None:
    if deadline is None:
        deadline = monotonic() + _SECONDS
    try:
        if not upgrade.path_executable('uv'):
            return None
        prefix = Path(sys.prefix).resolve()
        root = upgrade.checkout_root()
        tool, requirement = upgrade._installation(prefix, root)
        env = {k: v for k, v in upgrade.git_environment().items() if not k.upper().startswith('GIT_TRACE')}
        env.update(GIT_TERMINAL_PROMPT='0', GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1',
                   GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0')
        if root is None:
            if requirement is None:
                return None
            ref, installed, ambiguous = _tool_source(prefix, requirement, env, deadline)
            source = requirement['git']
        else:
            if requirement is not None and requirement.keys() != {'name', 'editable'}:
                return None
            ref, installed, source = _checkout(root, env, deadline)
            ambiguous = False
        if not _SHA.fullmatch(installed):
            return None
        if ref is None:
            ref = _json('', deadline)['default_branch']
        # Compare locally against public lists. Never transmit a local SHA or ref,
        # which might describe unpublished work even in an official checkout.
        tip = next((b['commit']['sha'] for b in _public_pages('/branches', deadline) if b['name'] == ref), None)
        if not tip or not _SHA.fullmatch(tip) or installed == tip:
            return None
        if ambiguous and any(t['name'] == ref for t in _public_pages('/tags', deadline)):
            return None
        if not any(c['sha'] == installed or any(p['sha'] == installed for p in c['parents'])
                   for c in _public_pages(f'/commits?sha={tip}', deadline)):
            return None
        identity = [str(prefix), str(root) if root else None, tool, source, ref, installed, tip]
        return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, HTTPException,
            subprocess.SubprocessError, RecursionError):
        return None


async def available_update() -> str | None:
    """Return a revalidatable opaque token, or None when no safe update is proven."""
    if os.environ.get('UV_OFFLINE', '').strip().lower() in ('1', 'true', 'yes', 'on'):
        return None
    # Socket timeouts do not bound DNS or trickled headers. Isolate the whole check,
    # including local Git, from the TUI and give it one hard wall-clock timeout.
    proc = None
    try:
        script = Path(__file__).resolve()
        # Leave the worker time to reap a timed-out Git child before terminating it.
        deadline = monotonic() + _SECONDS - 0.25
        async with asyncio.timeout(_SECONDS):
            proc = await asyncio.create_subprocess_exec(
                sys.executable, '-I', '-B', str(script), str(deadline), cwd=script.parent,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={k: v for k, v in os.environ.items() if k.upper() != 'SSLKEYLOGFILE'},
            )
            stdout, _ = await proc.communicate()
        if proc.returncode == 0 and re.fullmatch(b'[0-9a-f]{64}', stdout):
            return stdout.decode('ascii')
    except (OSError, subprocess.SubprocessError, NotImplementedError):
        pass
    finally:
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
    return None


if (__name__ == '__main__' and len(sys.argv) == 2
        and Path(upgrade.__file__).resolve().parent == Path(__file__).resolve().parent):
    if token := _probe(float(sys.argv[1])):
        sys.stdout.write(token)
