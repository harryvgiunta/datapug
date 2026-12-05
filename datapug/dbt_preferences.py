"""Source-workspace preferences for models generated in dbt chat."""
from dataclasses import dataclass


@dataclass(frozen=True)
class DbtPreferences:
    config_header: bool = False
    source_ctes: bool = False
    transform_ctes: bool = False
    final_cte: bool = False
    section_comments: bool = False
