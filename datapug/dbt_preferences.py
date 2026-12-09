"""Preferences for AI-assisted dbt workflows."""
from dataclasses import dataclass

POST_AI_HOOKS = ("list", "compile", "run", "build", "test")
DBT_EXECUTION_HOOKS = frozenset({"run", "build", "test"})


@dataclass(frozen=True)
class DbtPreferences:
    config_header: bool = False
    source_ctes: bool = False
    transform_ctes: bool = False
    final_cte: bool = False
    section_comments: bool = False
