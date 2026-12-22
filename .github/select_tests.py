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
    'datapug/ai/*': ('ai_client', 'native_ai', 'omp_runtime'),
    'datapug/ai/omp_rpc.py': ('omp_rpc', 'omp_runtime'),
    'datapug/ai/proxy.py': ('omp_rpc',),
    'datapug/ai/rpc_forms.py': ('omp_rpc', 'ai_tabs'),
    'datapug/ai/host_tools.py': ('omp_runtime', 'native_ai', 'postgres_explain'),
    'datapug/ai/tasks.py': ('omp_runtime', 'omp_acceptance_tui'),
    'datapug/ai/runtime.py': ('omp_runtime', 'ai_tabs', 'omp_acceptance_tui'),
    'datapug/ai/sql_completion.py': ('ai_completion', 'omp_acceptance_tui'),
    'datapug/ai/evidence.py': ('ai_evidence',),
    'datapug/ai/dbt_documentation.py': ('dbt_ai_documentation', 'dbt_document_ai_tui'),
    'datapug/ai/skills/*': ('omp_runtime',),
    'datapug/dbt_doc_types.py': ('dbt_project_docs', 'dbt_ai_documentation'),
    'datapug/dbt_run_status.py': ('dbt_run_ai_fix', 'model_badges_and_baseline'),
    'datapug/dbt_artifact_checks.py': ('dbt_unit_creation', 'problem_ai_fix'),
    'datapug/tui/ai.py': ('ai_tabs', 'assistant_gesture_matrix', 'omp_acceptance_tui'),
    'packages/datapug-dbt/datapug_dbt/*': ('dbt_workspace',),
    'packages/datapug-dbt/datapug_dbt/tui/*': ('dbt_workspace',),
    'packages/datapug-dbt/datapug_dbt/ai/*': ('omp_runtime', 'dbt_ai_documentation'),
    'datapug/extensions.py': ('extension_boundary', 'native_tui'),
    'datapug/fs.py': ('extension_boundary', 'git_status', 'dbt_file_publication'),
    'datapug/git.py': ('git_status', 'git_status_tui'),
    'datapug/sql_analysis.py': ('dbt_analysis', 'live_diagnostic_tui'),
    'datapug/sql_lint.py': ('dbt_analysis',),
    'datapug/tui/sql_authoring.py': ('live_diagnostic_tui', 'alias_navigation_tui'),
    'datapug/tui/dialogs.py': ('native_tui', 'git_status_tui'),
    'datapug/dbt_run.py': ('dbt_run', 'dbt_preview', 'dbt_commands_tui'),
    'datapug/dbt_profiles.py': ('dbt_profiles', 'tui_dbt_targets'),
    'datapug/managed_profile.py': ('managed_profile',),
    'datapug/tui/dbt.py': ('dbt_workspace', 'managed_profile', 'tui_dbt_targets'),
    'datapug/tui/dbt_targets.py': ('tui_dbt_targets', 'shared_dbt_projects'),
    'datapug/dbt_impact.py': ('dbt_impact',),
    'datapug/dbt_investigation.py': ('dbt_investigation',),
    'datapug/dbt_rename.py': ('dbt_symbol_safety', 'dbt_symbol_navigation'),
    'datapug/dbt_column_rename.py': ('dbt_symbol_safety', 'dbt_column_flow'),
    'datapug/dbt_selector.py': ('lineage_diff_and_selector',),
    'datapug/dbt_docs.py': ('dbt_project_docs',),
    'datapug/pagila*.py': ('pagila_sqlite_project', 'pagila_sqlite_menu', 'pagila_dbt_setup',
                            'pagila_document_project', 'pagila_replica', 'example_repeat'),
    'datapug/*git*': ('git_status', 'git_status_tui'),
    'datapug/shadow_git.py': ('shadow_git', 'unified_diff_tui'),
    'datapug/diff_state.py': ('shadow_git', 'unified_diff_tui'),
    'datapug/lineage_diff.py': ('lineage_diff_and_selector', 'unified_diff_tui'),
    'datapug/tui/diff_view.py': ('unified_diff_tui', 'lineage_diff_and_selector'),
    'datapug/tui/lineage_*': ('lineage_canvas', 'lineage_workspace'),
    'datapug/lineage_layout.py': ('lineage_layout', 'lineage_canvas'),
    'datapug/*yaml*': ('yaml_form_document',),
    'datapug/engine/*': ('native_engine', 'dev_cleanup'),
    'datapug/engine/d1api.py': ('d1_engine', 'd1_session', 'd1_tui'),
    'datapug/engine/pg_workload.py': ('pg_workload',),
    'datapug/engine/result_schema.py': ('result_schema_refresh', 'projection_origins'),
    'datapug/schema_cache.py': ('schema_cache_store', 'schema_cache_session', 'offline_cache_tui'),
    'datapug/run_history.py': ('dbt_run_history',),
    'datapug/migration.py': ('pgtui_migration',),
    'datapug/quality.py': ('sql_quality',),
    'datapug/tui/fn.py': ('function_picker', 'native_session'),
    'datapug/tui/problems.py': ('problems_workflow', 'problem_row_controls'),
    'datapug/tui/add_source.py': ('edit_connection', 'clone_connection'),
    'datapug/tui/connection.py': ('native_session', 'edit_connection'),
    'datapug/tui/results.py': ('results', 'grid_gesture_matrix', 'captured_plans'),
    'datapug/tui/plans.py': ('captured_plans', 'postgres_explain'),
    'datapug/tui/evidence.py': ('ai_evidence',),
    'datapug/tui/destinations.py': ('execution_destinations', 'tui_dbt_targets'),
    'datapug/tui/setup_guide.py': ('setup_guide_state', 'setup_guide_tui'),
    'datapug/tui/page_details.py': ('page_details',),
    'datapug/tui/query_activity.py': ('query_activity_tabs', 'query_activity_widgets'),
    'datapug/tui/review_controls.py': ('unified_diff_tui', 'change_review'),
    'datapug/*sql.py': ('native_sql', 'completion_scopes'),
    'datapug/*format*': ('format_spacing', 'editor_tools'),
    'datapug/*diagnostic*': ('query_diagnostic_tui',),
    'datapug/tui/*edit*': ('editor_gesture_matrix',),
    'datapug/tui/*run*': ('query_toolbar', 'runs_panel'),
    'datapug/tui/*layout*': ('responsive_workspace',),
    'datapug/tui/*.tcss': ('responsive_workspace', 'grid_gesture_matrix'),
    'datapug/tui/app.py': ('native_tui', 'workspace_gesture_matrix'),
    'datapug/tui/session.py': ('native_session', 'd1_session', 'shared_dbt_projects'),
    'datapug/storage.py': ('native_storage', 'd1_storage', 'shared_dbt_projects'),
    'datapug/tui/settings.py': ('provider_settings_tui', 'workspace_action_boundaries', 'managed_profile'),
    'datapug/*parquet*': ('native_engine', 'native_session'),
    'datapug/*keybindings*': ('editor_gesture_matrix',),
    'tests/d1_support.py': ('d1_engine', 'd1_tui'),
    'tests/toolbar_support.py': ('query_toolbar', 'execution_destinations'),
    'install.sh': ('install',),
    '.github/workflows/release.yml': ('release_gates',),
}


def select(changes):
    suites = set()
    for path in changes:
        file = Path(path)
        if path.startswith(('tests/', 'packages/datapug-dbt/tests/')) and file.name.startswith('test_') and file.suffix == '.py':
            if file.is_file():
                suites.add(path)
            continue
        names = {name for pattern, group in RULES.items() if fnmatchcase(path, pattern) for name in group}
        if path.startswith('datapug/'):
            if Path(f'tests/test_{file.stem}.py').is_file():
                names.add(file.stem)
            if not names:
                names.add('native_tui' if path.startswith('datapug/tui/') else 'native_session')
        elif path.startswith('packages/datapug-dbt/datapug_dbt/'):
            if Path(f'tests/test_{file.stem}.py').is_file():
                names.add(file.stem)
            suites.add('packages/datapug-dbt/tests/test_dbt_extension.py')
        if path in {'tests/conftest.py', 'uv.lock', 'pyproject.toml', 'packages/datapug-dbt/pyproject.toml',
                    '.github/workflows/ci.yml', '.github/workflows/dev.yml', '.github/select_tests.py'}:
            names.update(('cli_exit', 'native_sql', 'extension_boundary'))
        suites.update(f'tests/test_{name}.py' for name in names if Path(f'tests/test_{name}.py').is_file())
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
