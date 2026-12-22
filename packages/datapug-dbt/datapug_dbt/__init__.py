"""Official dbt extension for DataPug (registered via datapug.extensions entry points)."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from datapug.extensions import API_VERSION, DataPugExtension, ExtensionInfo, ExtensionRegistry
from datapug.fs import register_project_files_opener

DBT_AI_SKILLS: tuple[str, ...] = (
    "dbt-model-authoring",
    "dbt-test-authoring",
    "dbt-macro-authoring",
    "dbt-repair",
    "dbt-refactor",
    "dbt-documentation",
)


class DbtExtension(DataPugExtension):
    """Official dbt extension provider registered with DataPug's ExtensionRegistry."""

    info = ExtensionInfo(
        id="dbt",
        name="DataPug dbt Extension",
        version="0.1.0",
        api_version=API_VERSION,
        description="dbt Explorer, Jinja IntelliSense/diagnostics, Runs, Lineage, YAML sheet, and dbt AI skills.",
    )

    def css_paths(self) -> tuple[Path, ...]:
        css = Path(__file__).resolve().parent / "tui" / "dbt.tcss"
        return (css,) if css.is_file() else ()

    def skill_packages(self) -> tuple[tuple[str, str], ...]:
        return tuple((name, "datapug_dbt.ai.skills") for name in DBT_AI_SKILLS)

    def register(self, registry: ExtensionRegistry) -> None:
        from datapug_dbt.dbt_files import DbtFiles

        register_project_files_opener(DbtFiles)
        registry.register_dbt(self)

    # -- Backend capability hooks -------------------------------------------

    def discover_dbt_project(self, directory: str | Path) -> Path:
        from datapug_dbt.dbt_run import discover_dbt_project

        return discover_dbt_project(directory)

    def resolve_dbt_command_context(
        self,
        project_root: Path | None,
        *,
        runtime_override: str = "",
        target_settings: Any = None,
        base_env: Mapping[str, str] | None = None,
    ) -> Any:
        from datapug_dbt.dbt_command_runner import resolve_dbt_command_context

        return resolve_dbt_command_context(
            project_root,
            runtime_override=runtime_override,
            target_settings=target_settings,
            base_env=base_env,
        )

    def apply_dbt_runtime_to_spec(
        self,
        spec: Any,
        ctx: Any,
        *,
        guard: Callable[[Any], None] | None = None,
    ) -> Any:
        from datapug_dbt.dbt_command_runner import apply_dbt_runtime_to_spec

        return apply_dbt_runtime_to_spec(spec, ctx, guard=guard)

    def jinja_guidance(self) -> str:
        from datapug_dbt.ai.dbt_validation import JINJA_GUIDANCE

        return JINJA_GUIDANCE

    def validate_dbt_sql_error(self, sql: str, dialect: str, *, dbt_file: bool = True) -> str | None:
        from datapug_dbt.ai.dbt_validation import DbtJinjaError, validate_dbt_sql

        try:
            validate_dbt_sql(sql, dialect, dbt_file=dbt_file)
        except DbtJinjaError as exc:
            return str(exc)
        return None

    def apply_yaml_review_entry(self, old: str, new: str, entry: Any) -> str:
        from datapug_dbt.yaml_review import apply_entry

        return apply_entry(old, new, entry)

    # -- TUI & authoring capability hooks -----------------------------------

    def dbt_layout_edits(self, *args: Any, **kwargs: Any):
        from datapug_dbt.tui.dbt_layout import dbt_layout_edits

        return dbt_layout_edits(*args, **kwargs)

    def dbt_format_error_type(self) -> type[Exception]:
        from datapug_dbt.tui.dbt_layout import DbtFormatError

        return DbtFormatError

    def cli_completion_module(self) -> Any:
        from datapug_dbt import dbt_cli_completion

        return dbt_cli_completion

    def find_dbt_runtime(self, *args: Any, **kwargs: Any) -> Any:
        from datapug_dbt.dbt_run import find_dbt_runtime

        return find_dbt_runtime(*args, **kwargs)

    def uv_run_dbt_runtime(self) -> str:
        from datapug_dbt.dbt_run import UV_RUN_DBT_RUNTIME

        return UV_RUN_DBT_RUNTIME

    def postgres_route(self, *args: Any, **kwargs: Any) -> Any:
        from datapug_dbt.dbt_profiles import postgres_route

        return postgres_route(*args, **kwargs)

    def review_plan_node(self, *args: Any, **kwargs: Any) -> Any:
        from datapug_dbt.tui.evidence import review_plan_node

        return review_plan_node(*args, **kwargs)

    def open_project_search_screen(self, *args: Any, **kwargs: Any) -> Any:
        from datapug_dbt.tui.dbt_search import ProjectSearchScreen

        return ProjectSearchScreen(*args, **kwargs)

    def project_search_module(self) -> Any:
        from datapug_dbt import project_search

        return project_search

    def dbt_tui_module(self) -> Any:
        from datapug_dbt.tui import dbt as dbt_tui

        return dbt_tui

    def lineage_modules(self) -> dict[str, Any]:
        from datapug_dbt.tui import lineage_canvas, lineage_inspector, lineage_workspace

        return {
            "canvas": lineage_canvas,
            "inspector": lineage_inspector,
            "workspace": lineage_workspace,
        }

    def evidence_module(self) -> Any:
        from datapug_dbt.ai import evidence as ai_evidence
        from datapug_dbt.tui import evidence as tui_evidence

        return ai_evidence, tui_evidence

    def run_status_module(self) -> Any:
        from datapug_dbt import dbt_run_status

        return dbt_run_status

    def ignore_class(self) -> type[Any]:
        from datapug_dbt.dbt_ignore import DbtIgnore

        return DbtIgnore

    def target_settings_class(self) -> type[Any]:
        from datapug_dbt.dbt_profiles import DbtTargetSettings

        return DbtTargetSettings

    def dbt_selector_module(self) -> Any:
        from datapug_dbt import dbt_selector

        return dbt_selector

    def lineage_diff_module(self) -> Any:
        from datapug_dbt import lineage_diff

        return lineage_diff

    def prepare_dbt_run(self, *args: Any, **kwargs: Any) -> Any:
        from datapug_dbt.dbt_run import prepare_dbt_run

        return prepare_dbt_run(*args, **kwargs)

    def cte_selection_module(self) -> Any:
        from datapug import cte_selection

        return cte_selection

    def dbt_module(self) -> Any:
        from datapug_dbt import dbt as dbt_mod

        return dbt_mod

    def dbt_profiles_module(self) -> Any:
        from datapug_dbt import dbt_profiles

        return dbt_profiles

    def managed_profile_module(self) -> Any:
        from datapug_dbt import managed_profile

        return managed_profile

    def dbt_run_module(self) -> Any:
        from datapug_dbt import dbt_run

        return dbt_run

    def dbt_files_module(self) -> Any:
        from datapug_dbt import dbt_files

        return dbt_files

    def dbt_analysis_module(self) -> Any:
        from datapug_dbt import dbt_analysis

        return dbt_analysis

    def dbt_index_module(self) -> Any:
        from datapug_dbt import dbt_index

        return dbt_index

    def jinja_tags(self, text: str, *, strict: bool = False) -> Any:
        from datapug_dbt.dbt_index import _tags

        return _tags(text, strict=strict)

    def dbt_authoring_module(self) -> Any:
        from datapug_dbt.tui import dbt_authoring

        return dbt_authoring

    def app_symbols(self) -> Any:
        cached = getattr(self, "_app_symbols_cache", None)
        if cached is None:
            cached = _DbtAppSymbols()
            self._app_symbols_cache = cached
        return cached

    def app_modules(self) -> dict[str, Any]:
        """Lazy accessor bundle for dbt modules used by DataPugApp extension hooks."""
        from datapug import cte_selection
        from datapug_dbt import dbt, dbt_cli_completion, dbt_create, dbt_delete, dbt_edits, dbt_exposures, dbt_files, dbt_generic_tests, dbt_index, dbt_move, dbt_preview, dbt_profiles, dbt_rename, dbt_run, dbt_run_status, dbt_source_edits, dbt_sqlite_catalog, dbt_vars, pagila_sqlite, project_tools, run_history, yaml_form
        from datapug_dbt.tui import dbt as tui_dbt, dbt_authoring, dbt_exposures as tui_dbt_exposures, dbt_impact, dbt_maintenance, dbt_model_tests, dbt_setup, dbt_targets, dbt_unit_tests, lineage_canvas, lineage_inspector, lineage_workspace, model_badges, project_tools as tui_project_tools, runs, workspace_runs, yaml_form as tui_yaml_form

        return {
            "cte_selection": cte_selection,
            "dbt": dbt,
            "dbt_cli_completion": dbt_cli_completion,
            "dbt_create": dbt_create,
            "dbt_delete": dbt_delete,
            "dbt_edits": dbt_edits,
            "dbt_exposures": dbt_exposures,
            "dbt_files": dbt_files,
            "dbt_generic_tests": dbt_generic_tests,
            "dbt_index": dbt_index,
            "dbt_move": dbt_move,
            "dbt_preview": dbt_preview,
            "dbt_profiles": dbt_profiles,
            "dbt_rename": dbt_rename,
            "dbt_run": dbt_run,
            "dbt_run_status": dbt_run_status,
            "dbt_source_edits": dbt_source_edits,
            "dbt_sqlite_catalog": dbt_sqlite_catalog,
            "dbt_vars": dbt_vars,
            "pagila_sqlite": pagila_sqlite,
            "project_tools": project_tools,
            "run_history": run_history,
            "yaml_form": yaml_form,
            "tui_dbt": tui_dbt,
            "dbt_authoring": dbt_authoring,
            "tui_dbt_exposures": tui_dbt_exposures,
            "dbt_impact": dbt_impact,
            "dbt_maintenance": dbt_maintenance,
            "dbt_model_tests": dbt_model_tests,
            "dbt_setup": dbt_setup,
            "dbt_targets": dbt_targets,
            "dbt_unit_tests": dbt_unit_tests,
            "lineage_canvas": lineage_canvas,
            "lineage_inspector": lineage_inspector,
            "lineage_workspace": lineage_workspace,
            "model_badges": model_badges,
            "tui_project_tools": tui_project_tools,
            "runs": runs,
            "workspace_runs": workspace_runs,
            "tui_yaml_form": tui_yaml_form,
        }


class _DbtAppSymbols:
    """Lazy attribute cache resolving dbt extension classes and helpers for DataPugApp."""

    _SPEC: dict[str, tuple[str, str]] = {
        # Backend dbt modules
        "RunFailureItem": ("datapug_dbt.dbt_run_status", "RunFailureItem"),
        "RunFixRequest": ("datapug_dbt.dbt_run_status", "RunFixRequest"),
        "is_failed_node_status": ("datapug_dbt.dbt_run_status", "is_failed_node_status"),
        "apply_dbt_runtime_to_spec": ("datapug_dbt.dbt_command_runner", "apply_dbt_runtime_to_spec"),
        "resolve_dbt_command_context": ("datapug_dbt.dbt_command_runner", "resolve_dbt_command_context"),
        "DbtCompileRequired": ("datapug_dbt.dbt", "DbtCompileRequired"),
        "ArtifactFolder": ("datapug_dbt.dbt_create", "ArtifactFolder"),
        "create_project_file": ("datapug_dbt.dbt_create", "create_project_file"),
        "can_delete_file_path": ("datapug_dbt.dbt_delete", "can_delete_file_path"),
        "DbtDraft": ("datapug_dbt.dbt_edits", "DbtDraft"),
        "add_description": ("datapug_dbt.dbt_edits", "add_description"),
        "save_dbt_drafts": ("datapug_dbt.dbt_edits", "save_dbt_drafts"),
        "exposure_upstream_selector": ("datapug_dbt.dbt_exposures", "exposure_upstream_selector"),
        "DbtFiles": ("datapug_dbt.dbt_files", "DbtFiles"),
        "reference_at": ("datapug_dbt.dbt_files", "reference_at"),
        "GenericTest": ("datapug_dbt.dbt_generic_tests", "GenericTest"),
        "discover_generic_tests": ("datapug_dbt.dbt_generic_tests", "discover_generic_tests"),
        "DbtIndex": ("datapug_dbt.dbt_index", "DbtIndex"),
        "DbtFileMove": ("datapug_dbt.dbt_move", "DbtFileMove"),
        "apply_file_move": ("datapug_dbt.dbt_move", "apply_file_move"),
        "dbt_preview_query": ("datapug_dbt.dbt_preview", "dbt_preview_query"),
        "DbtTarget": ("datapug_dbt.dbt_profiles", "DbtTarget"),
        "DbtTargetSettings": ("datapug_dbt.dbt_profiles", "DbtTargetSettings"),
        "DbtRenamePlan": ("datapug_dbt.dbt_rename", "DbtRenamePlan"),
        "ParsedDbtCommand": ("datapug_dbt.dbt_cli_completion", "ParsedDbtCommand"),
        "UV_RUN_DBT_RUNTIME": ("datapug_dbt.dbt_run", "UV_RUN_DBT_RUNTIME"),
        "DbtModelCommand": ("datapug_dbt.dbt_run", "DbtModelCommand"),
        "DbtRun": ("datapug_dbt.dbt_run", "DbtRun"),
        "DbtRunResult": ("datapug_dbt.dbt_run", "DbtRunResult"),
        "dbt_artifact_current": ("datapug_dbt.dbt_run", "dbt_artifact_current"),
        "find_dbt_runtime": ("datapug_dbt.dbt_run", "find_dbt_runtime"),
        "prepare_dbt_query_preview": ("datapug_dbt.dbt_run", "prepare_dbt_query_preview"),
        "prepare_dbt_run": ("datapug_dbt.dbt_run", "prepare_dbt_run"),
        "full_refresh_incremental_blast_radius": ("datapug_dbt.dbt_run", "full_refresh_incremental_blast_radius"),
        "plan_source_table": ("datapug_dbt.dbt_source_edits", "plan_source_table"),
        "validate_source_path": ("datapug_dbt.dbt_source_edits", "validate_source_path"),
        "read_sqlite_catalog": ("datapug_dbt.dbt_sqlite_catalog", "read_sqlite_catalog"),
        "sqlite_catalog_identity": ("datapug_dbt.dbt_sqlite_catalog", "sqlite_catalog_identity"),
        "PROJECT_YAML": ("datapug_dbt.dbt_vars", "PROJECT_YAML"),
        "VARS_YAML": ("datapug_dbt.dbt_vars", "VARS_YAML"),
        "SQLITE_UV_RUNTIME": ("datapug_dbt.pagila_sqlite", "SQLITE_UV_RUNTIME"),
        "format_buffer_with_tool": ("datapug_dbt.project_tools", "format_buffer_with_tool"),
        "RunNode": ("datapug_dbt.run_history", "RunNode"),
        "RunRecord": ("datapug_dbt.run_history", "RunRecord"),
        "YamlFormError": ("datapug_dbt.yaml_form", "YamlFormError"),
        # TUI dbt modules
        "ColumnTestChoice": ("datapug_dbt.tui.dbt", "ColumnTestChoice"),
        "ColumnTestEdit": ("datapug_dbt.tui.dbt", "ColumnTestEdit"),
        "DBTScreen": ("datapug_dbt.tui.dbt", "DBTScreen"),
        "DbtCreateScreen": ("datapug_dbt.tui.dbt", "DbtCreateScreen"),
        "DbtDeleteFolderScreen": ("datapug_dbt.tui.dbt", "DbtDeleteFolderScreen"),
        "DbtDeleteFileScreen": ("datapug_dbt.tui.dbt", "DbtDeleteFileScreen"),
        "DbtDepsScreen": ("datapug_dbt.tui.dbt", "DbtDepsScreen"),
        "DbtColumnTestScreen": ("datapug_dbt.tui.dbt", "DbtColumnTestScreen"),
        "DbtExplorer": ("datapug_dbt.tui.dbt", "DbtExplorer"),
        "DbtFullRefreshConfirmScreen": ("datapug_dbt.tui.dbt", "DbtFullRefreshConfirmScreen"),
        "DbtModelScreen": ("datapug_dbt.tui.dbt", "DbtModelScreen"),
        "DbtMoveScreen": ("datapug_dbt.tui.dbt", "DbtMoveScreen"),
        "DbtNewModelScreen": ("datapug_dbt.tui.dbt", "DbtNewModelScreen"),
        "DbtRemoveProjectScreen": ("datapug_dbt.tui.dbt", "DbtRemoveProjectScreen"),
        "DbtRenameScreen": ("datapug_dbt.tui.dbt", "DbtRenameScreen"),
        "DbtRunChoice": ("datapug_dbt.tui.dbt", "DbtRunChoice"),
        "DbtRunOperationScreen": ("datapug_dbt.tui.dbt", "DbtRunOperationScreen"),
        "DbtRunOptions": ("datapug_dbt.tui.dbt", "DbtRunOptions"),
        "DbtRunOptionsForm": ("datapug_dbt.tui.dbt", "DbtRunOptionsForm"),
        "DbtRunScreen": ("datapug_dbt.tui.dbt", "DbtRunScreen"),
        "DbtRunSelection": ("datapug_dbt.tui.dbt", "DbtRunSelection"),
        "DbtTestScreen": ("datapug_dbt.tui.dbt", "DbtTestScreen"),
        "DbtVarsScreen": ("datapug_dbt.tui.dbt", "DbtVarsScreen"),
        "DbtAuthoring": ("datapug_dbt.tui.dbt_authoring", "DbtAuthoring"),
        "DbtProblems": ("datapug_dbt.tui.dbt_authoring", "DbtProblems"),
        "ExposureEditorScreen": ("datapug_dbt.tui.dbt_exposures", "ExposureEditorScreen"),
        "ExposuresManagerScreen": ("datapug_dbt.tui.dbt_exposures", "ExposuresManagerScreen"),
        "open_dbt_impact": ("datapug_dbt.tui.dbt_impact", "open_dbt_impact"),
        "ModelTestsScreen": ("datapug_dbt.tui.dbt_model_tests", "ModelTestsScreen"),
        "open_model_tests": ("datapug_dbt.tui.dbt_model_tests", "open_model_tests"),
        "DbtLineage": ("datapug_dbt.tui.lineage_inspector", "DbtLineage"),
        "LineageCanvas": ("datapug_dbt.tui.lineage_canvas", "LineageCanvas"),
        "LineageAIPromptScreen": ("datapug_dbt.tui.lineage_workspace", "LineageAIPromptScreen"),
        "LineageActions": ("datapug_dbt.tui.lineage_workspace", "LineageActions"),
        "LineageCodePopup": ("datapug_dbt.tui.lineage_workspace", "LineageCodePopup"),
        "LineageEditorWindow": ("datapug_dbt.tui.lineage_workspace", "LineageEditorWindow"),
        "LineageWorkspace": ("datapug_dbt.tui.lineage_workspace", "LineageWorkspace"),
        "ProjectMaintenanceScreen": ("datapug_dbt.tui.dbt_maintenance", "ProjectMaintenanceScreen"),
        "CreatedProject": ("datapug_dbt.tui.dbt_setup", "CreatedProject"),
        "DbtSetupScreen": ("datapug_dbt.tui.dbt_setup", "DbtSetupScreen"),
        "FirstQueryHint": ("datapug_dbt.tui.dbt_setup", "FirstQueryHint"),
        "OpenDbtProject": ("datapug_dbt.tui.dbt_setup", "OpenDbtProject"),
        "ProjectTargets": ("datapug_dbt.tui.dbt_targets", "ProjectTargets"),
        "reconnect_profile": ("datapug_dbt.tui.dbt_targets", "reconnect_profile"),
        "create_for_model": ("datapug_dbt.tui.dbt_unit_tests", "create_for_model"),
        "review_at_cursor": ("datapug_dbt.tui.dbt_unit_tests", "review_at_cursor"),
        "WorkspaceModelBadges": ("datapug_dbt.tui.model_badges", "WorkspaceModelBadges"),
        "collect_workspace_badges": ("datapug_dbt.tui.model_badges", "collect_workspace_badges"),
        "ProjectSearchScreen": ("datapug_dbt.tui.dbt_search", "ProjectSearchScreen"),
        "RepoFormatterTrustScreen": ("datapug_dbt.tui.project_tools", "RepoFormatterTrustScreen"),
        "ProjectToolsScreen": ("datapug_dbt.tui.project_tools", "ProjectToolsScreen"),
        "WorkspaceRuns": ("datapug_dbt.tui.workspace_runs", "WorkspaceRuns"),
        "RunsPanel": ("datapug_dbt.tui.runs", "RunsPanel"),
        "_run_node_name": ("datapug_dbt.tui.runs", "_name"),
        "YamlForm": ("datapug_dbt.tui.yaml_form", "YamlForm"),
    }

    def __getattr__(self, name: str) -> Any:
        spec = self._SPEC.get(name)
        if spec is None:
            raise AttributeError(name)
        import importlib

        mod_name, attr = spec
        value = getattr(importlib.import_module(mod_name), attr)
        setattr(self, name, value)
        return value

