"""Explicitly update the DataPug environment that loaded this module."""

from contextlib import contextmanager
import filecmp
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tomllib
from uuid import uuid4

from datapug.upgrade_checkout import checkout_root, git_environment, path_executable, pull_checkout


class _Unsupported(ValueError):
    pass


def _tool_bin(tool: dict, prefix: Path) -> Path:
    """uv replaces *all* recorded launchers; none may belong to another tool."""
    scripts = Path(sysconfig.get_path('scripts'))
    bin_dir = None
    suffix = '.exe' if os.name == 'nt' else ''
    found = False
    for entry in tool['entrypoints']:
        name = entry['name']
        target = Path(entry['install-path'])
        filename = name + suffix if suffix and not name.lower().endswith(suffix) else name
        local = scripts / filename
        if (not target.is_absolute() or target.name != filename or scripts.parent.resolve() != prefix
                or (bin_dir is not None and bin_dir != target.parent)
                or not target.is_file() or not local.is_file()
                or not (target.samefile(local) or (os.name == 'nt' and filecmp.cmp(target, local, shallow=False)))):
            raise _Unsupported('A recorded uv launcher is missing or belongs to another installation. '
                               'Repair this tool with its original uv tool install command.')
        bin_dir = target.parent
        found |= filename == 'datapug' + suffix
    if not found or bin_dir is None:
        raise _Unsupported('No DataPug launcher in the running uv tool receipt. Use the original installer.')
    return bin_dir


def _installation(prefix: Path, root: Path | None) -> tuple[dict[str, str] | None, dict | None]:
    """Identify the exact installation native upgrade will mutate, including its requirement."""
    receipt = prefix / 'uv-receipt.toml'
    if not receipt.exists():
        config = prefix / 'pyvenv.cfg'
        if (root is None or prefix != root / '.venv' or not config.is_file() or not any(
                line.startswith('uv = ') for line in config.read_text(encoding='utf-8').splitlines())):
            raise _Unsupported('Cannot identify this installation as a DataPug uv tool or its checkout uv '
                               'environment. Use the original installer to update it.')
        return None, None
    if prefix.name != 'datapug':
        raise _Unsupported('DataPug is part of a different uv tool. Update it through that tool instead.')
    try:
        with receipt.open('rb') as f:
            tool = tomllib.load(f)['tool']
        requirement = tool['requirements'][0]
        if not isinstance(requirement, dict) or requirement.get('name') != 'datapug':
            raise _Unsupported('The running uv tool does not record DataPug as its primary requirement. '
                               'Use the original installer.')
        if 'editable' in requirement:
            source = Path(requirement['editable'])
            if root is None or not source.is_absolute() or source.resolve() != root:
                raise _Unsupported('The editable uv tool does not point to the loaded DataPug checkout. '
                                   'Launch the intended installation or repair it with its original installer.')
        elif 'git' in requirement:
            installed = Path(sysconfig.get_path('purelib')) / 'datapug' / 'upgrade.py'
            # A cache hardlink can give two separate installations the same inode.
            if root is not None or installed != Path(__file__).absolute():
                raise _Unsupported('The loaded DataPug package does not match the running uv tool. '
                                   'Launch its installed executable without a package path override.')
        else:
            raise _Unsupported('This uv tool does not track a Git source. For a release wheel, download the '
                               'desired wheel from DataPug GitHub Releases and reinstall it with uv tool '
                               'install --force <wheel-path>. Otherwise use your original install source.')
        bin_dir = _tool_bin(tool, prefix)
    except (KeyError, IndexError, TypeError, tomllib.TOMLDecodeError):
        raise _Unsupported('Cannot read the running uv tool receipt. Repair it with the original installer.') from None
    return {'UV_TOOL_DIR': str(prefix.parent), 'UV_TOOL_BIN_DIR': str(bin_dir)}, requirement


@contextmanager
def _replaceable_launcher(verb: str, env: dict[str, str]):
    """Windows can rename a running console .exe, but uv cannot unlink it."""
    if os.name != 'nt':
        yield
        return
    launcher = Path(sys.argv[0]).resolve()
    if launcher.name.lower() == 'datapug':  # Some console wrappers strip .exe.
        launcher = launcher.with_suffix('.exe')
    scripts = Path(sysconfig.get_path('scripts'))
    if launcher != scripts / 'datapug.exe' and not (
            verb == 'tool' and launcher == Path(env['UV_TOOL_BIN_DIR']) / 'datapug.exe'):
        yield  # python -m datapug has no console launcher to move.
        return

    parked = launcher.with_name(f'.datapug-{uuid4().hex}.previous')
    launcher.rename(parked)
    try:
        yield
    finally:
        if not launcher.exists() or filecmp.cmp(parked, launcher, shallow=False):
            # No-op, interrupted install, or the same wrapper pointing at updated code.
            parked.replace(launcher)
        else:
            # Keep the new entry point. Windows releases the old image only on exit.
            print(f'Windows retained the previous launcher at {parked}; it can be removed after this command exits.',
                  file=sys.stderr)


def _uv(uv: str, *args: str, cwd: Path, env: dict[str, str]) -> int:
    try:
        with _replaceable_launcher(args[0], env):
            return subprocess.run([uv, *args], cwd=cwd, env=env).returncode
    except OSError as exc:
        print(f'Cannot complete the uv update: {exc}', file=sys.stderr)
        return 1


def upgrade() -> int:
    """Return the outcome of the actual pull/sync or native uv tool upgrade."""
    uv = path_executable('uv')
    if not uv:
        print('DataPug upgrade requires uv. Install uv, add it to PATH, and retry.', file=sys.stderr)
        return 1
    root = checkout_root()
    prefix = Path(sys.prefix).resolve()
    try:
        tool_env, _ = _installation(prefix, root)
    except (OSError, ValueError) as exc:
        print(str(exc) if isinstance(exc, (OSError, _Unsupported)) else
              'Cannot identify this installation. Repair it with the original installer.', file=sys.stderr)
        return 1

    # Keep resolver credentials and network policies, not targets from the invoking dbt project.
    env = git_environment()
    for key in ('UV_CONFIG_FILE', 'UV_DIRECTORY', 'UV_WORKING_DIR', 'UV_WORKING_DIRECTORY', 'UV_PROJECT',
                'UV_PROJECT_ENVIRONMENT', 'UV_PYTHON', 'UV_FROZEN', 'UV_DRY_RUN', 'VIRTUAL_ENV'):
        env.pop(key, None)
    if root is not None:
        if code := pull_checkout(root):
            return code
    if tool_env is None:
        assert root is not None  # Validated as the checkout's .venv above.
        env['UV_PROJECT_ENVIRONMENT'] = str(root / '.venv')
        if code := _uv(uv, 'sync', '--locked', cwd=root, env=env):
            print(f'Git pull succeeded, but checkout dependencies did not sync. From {root}, run '
                  '`uv sync --locked` with UV_PROJECT_ENVIRONMENT unset, then retry `datapug upgrade`.',
                  file=sys.stderr)
            return code
    else:
        if root is None:
            print('Updating DataPug and its dependencies from the installed Git ref. '
                  'Branches track their remote; tags and pinned commits stay pinned.', flush=True)
        env.update(tool_env)
        if code := _uv(uv, 'tool', 'upgrade', 'datapug', '--no-config', cwd=prefix, env=env):
            if root is not None:
                print('Git pull succeeded, but the editable tool dependencies did not upgrade. '
                      'Resolve the uv error, then retry `datapug upgrade`.', file=sys.stderr)
            return code
    return 0
