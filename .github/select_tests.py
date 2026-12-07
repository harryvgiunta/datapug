"""Select focused dev-push checks. The full PR suite remains authoritative."""
from fnmatch import fnmatchcase
from pathlib import Path
import subprocess
import sys


# Each matching rule adds a small representative suite; exact module tests also run.
RULES = {
    'datapug/cli.py': ('cli_exit', 'opening', 'pgtui_migration', 'upgrade', 'startup_updates'),
    'datapug/__main__.py': ('cli_exit', 'upgrade'),
    'datapug/_terminal.py': ('startup_updates', 'cli_exit'),
    'datapug/update_check.py': ('update_check', 'startup_updates'),
    'datapug/completion/*': ('completion_candidates', 'completion_scopes', 'completion_live_popup'),
    'datapug/tui/*completion*': ('completion_tui', 'dbt_sql_completion'),
    'datapug/tui/palette.py': ('completion_live_popup', 'native_palette_matrix'),
    'datapug/ai/*': ('ai_client', 'native_ai'),
    'datapug/tui/ai.py': ('ai_tabs', 'assistant_gesture_matrix'),
    'datapug/*dbt*': ('dbt_workspace',),
    'datapug/*git*': ('git_status', 'git_status_tui'),
    'datapug/*yaml*': ('yaml_form_document',),
    'datapug/engine/*': ('native_engine',),
    'datapug/engine/d1api.py': ('d1_engine', 'd1_session'),
    'datapug/*sql.py': ('native_sql', 'completion_scopes'),
    'datapug/*format*': ('format_spacing', 'editor_tools'),
    'datapug/*diagnostic*': ('query_diagnostic_tui',),
    'datapug/tui/*edit*': ('editor_gesture_matrix',),
    'datapug/tui/*run*': ('query_toolbar', 'runs_panel'),
    'datapug/tui/*layout*': ('responsive_workspace',),
    'datapug/tui/*.tcss': ('responsive_workspace', 'grid_gesture_matrix'),
    'datapug/tui/app.py': ('native_tui', 'workspace_gesture_matrix'),
    'datapug/tui/session.py': ('native_session', 'd1_session'),
    'datapug/storage.py': ('native_storage', 'd1_storage'),
    'datapug/tui/settings.py': ('provider_settings_tui', 'workspace_action_boundaries'),
    'datapug/*parquet*': ('native_engine', 'native_session'),
    'datapug/*keybindings*': ('editor_gesture_matrix',),
    'tests/d1_support.py': ('d1_engine', 'd1_tui'),
    'tests/toolbar_support.py': ('query_toolbar', 'execution_destinations'),
    'install.sh': ('install',),
    'examples/*': ('pagila_sqlite_project',),
    '.github/workflows/release.yml': ('release_gates',),
}


def select(changes):
    suites = set()
    for path in changes:
        file = Path(path)
        if path.startswith('tests/') and file.name.startswith('test_') and file.suffix == '.py':
            if file.is_file():
                suites.add(path)
            continue
        names = {name for pattern, group in RULES.items() if fnmatchcase(path, pattern) for name in group}
        if path.startswith('datapug/'):
            if Path(f'tests/test_{file.stem}.py').is_file():
                names.add(file.stem)
            if not names:
                names.add('native_tui' if path.startswith('datapug/tui/') else 'native_session')
        if path in {'tests/conftest.py', 'uv.lock', 'pyproject.toml', '.github/workflows/ci.yml',
                    '.github/workflows/dev.yml', '.github/select_tests.py'}:
            names.update(('cli_exit', 'native_sql'))
        suites.update(f'tests/test_{name}.py' for name in names)
    return sorted(suites)


if __name__ == '__main__':
    before, after = sys.argv[1:]
    if before == '0' * 40:
        before = subprocess.check_output(['git', 'merge-base', 'origin/main', after], text=True).strip()
    paths = subprocess.check_output(['git', 'diff', '--no-renames', '--name-only', '-z', before, after]).decode().split('\0')
    chosen = select(paths)
    print('Selected:', *chosen, flush=True)
    if chosen:
        sys.exit(subprocess.call(['uv', 'run', '--locked', 'pytest', '-q', '--', *chosen]))
