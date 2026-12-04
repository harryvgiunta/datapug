"""User-editable SQL formatting profiles, shared by storage, settings and the formatter."""
from __future__ import annotations

from dataclasses import dataclass


FORMATTING_DIALECTS = {"postgres": "PostgreSQL", "duckdb": "DuckDB", "sqlite": "Cloudflare D1 (SQLite)"}


@dataclass(frozen=True, slots=True)
class FormattingProfile:
    keyword_case: str = "preserve"
    alias_case: str = "preserve"
    identifier_case: str = "preserve"
    type_case: str = "preserve"
    clause_alignment: str = "left"
    comma_placement: str = "preserve"
    projection_wrap: int = 5
    wrap_ctes: bool = True
    wrap_subqueries: bool = True
    wrap_joins: bool = True
    wrap_join_conditions: bool = True
    always_as: bool = False
    predicate_break: str = "and"
    wrap_case: bool = True
    normalize_spacing: bool = True
    operator_spacing: str = "inherit"
    comma_spacing: str = "inherit"
    parenthesis_spacing: str = "inherit"
    indent_size: int = 4
    continuation_indent: int = 4
    use_tabs: bool = False
    format_as_you_type: bool = False


DEFAULT_FORMATTING = FormattingProfile()
FormattingValue = str | int | bool


@dataclass(frozen=True, slots=True)
class FormatOption:
    key: str
    label: str
    help: str
    choices: tuple[tuple[str, str], ...] = ()
    bounds: tuple[int, int] | None = None  # No choices or bounds means a checkbox.

    def validate(self, value: object) -> None:
        if self.choices:
            if not isinstance(value, str) or not any(value == key for _, key in self.choices):
                raise ValueError(f"Choose a supported value for {self.label}.")
        elif self.bounds is not None:
            low, high = self.bounds
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{self.label} must be a whole number from {low} to {high}.")
        elif type(value) is not bool:
            raise ValueError(f"{self.label} must be on or off.")


_CASE = (("Do not change", "preserve"), ("Lower", "lower"), ("Upper", "upper"))
_SPACING = (("Follow general spacing", "inherit"), ("Preserve", "preserve"),
            ("One space", "space"), ("No space", "compact"))
FORMAT_GROUPS = (
    ("Editor", (
        FormatOption("format_as_you_type", "Format as you type",
                     "Format the SQL draft after a short typing pause, in one undo step."),
    )),
    ("Casing", (
        FormatOption("keyword_case", "Keywords", "Change the case of recognized SQL keywords.", _CASE),
        FormatOption("alias_case", "Aliases", "Change the case of recognized unquoted aliases.", _CASE),
        FormatOption("identifier_case", "Identifiers", "Change the case of bare ASCII identifiers; never change quoted names.", _CASE),
        FormatOption("type_case", "Types", "Change the case of recognized SQL types in casts and type declarations.", _CASE),
    )),
    ("Queries", (
        FormatOption("clause_alignment", "Align first word of clause", "Align clause keywords within each query.",
                     (("To left", "left"), ("To left with indent", "indented"), ("To right", "right"))),
        FormatOption("comma_placement", "Place commas", "Position SELECT and WITH list commas at line breaks. Auto follows the prevailing style in each list.",
                     (("Preserve", "preserve"), ("Leading", "leading"), ("Trailing", "trailing"), ("Auto", "auto"))),
        FormatOption("projection_wrap", "Wrap SELECT at N items", "Start one item per line from this count. 0 keeps existing line breaks only.",
                     bounds=(0, 100)),
        FormatOption("wrap_ctes", "Wrap CTE bodies", "Break inside CTE parentheses and start subsequent CTEs on new lines."),
        FormatOption("wrap_subqueries", "Wrap subqueries", "Put subquery bodies and closing parentheses on separate lines."),
        FormatOption("wrap_joins", "Wrap JOIN", "Start JOIN clauses on new lines."),
        FormatOption("wrap_join_conditions", "Wrap JOIN conditions", "Start JOIN ON and USING conditions on separate continuation lines."),
        FormatOption("always_as", "Always use AS for aliases", "Add AS to existing implicit aliases without generating new aliases."),
    )),
    ("Expressions", (
        FormatOption("predicate_break", "Break before predicates", "Break predicates in WHERE, HAVING, JOIN ON and DuckDB QUALIFY. Leave BETWEEN ... AND intact.",
                     (("Preserve", "preserve"), ("AND", "and"), ("AND and OR", "and_or"))),
        FormatOption("wrap_case", "Wrap CASE branches", "Indent WHEN and ELSE one level below CASE; align END with CASE and keep its alias on the same line."),
    )),
    ("Spacing", (
        FormatOption("normalize_spacing", "Collapse extra spaces",
                     "Reduce existing spaces and tabs between SQL tokens to one space. Keep line breaks and indentation."),
        FormatOption("operator_spacing", "Around operators", "Change horizontal gaps at recognized binary operators.", _SPACING),
        FormatOption("comma_spacing", "Between list items", "Change horizontal gaps after commas, leaving line breaks intact.", _SPACING),
        FormatOption("parenthesis_spacing", "Inside parentheses", "Change horizontal gaps inside non-empty parentheses.", _SPACING),
    )),
    ("Indentation", (
        FormatOption("indent_size", "Indent size", "Columns per nested query and indentation level.", bounds=(1, 16)),
        FormatOption("continuation_indent", "Continuation indent", "Additional columns for wrapped items and continuation lines.", bounds=(0, 32)),
        FormatOption("use_tabs", "Use tab character", "Use tabs at four-column stops and spaces for remaining indentation and alignment."),
    )),
)
_FORMAT_OPTIONS = {option.key: option for _, options in FORMAT_GROUPS for option in options}


def normalize_formatting_profiles(value: object) -> dict[str, dict[str, FormattingValue]]:
    """Return sparse, validated overrides. Omitted dialects and fields use the defaults."""
    if not isinstance(value, dict) or not value.keys() <= FORMATTING_DIALECTS.keys():
        raise ValueError("Invalid SQL formatting dialect profiles.")
    profiles = {}
    for dialect, fields in value.items():
        if not isinstance(fields, dict) or not fields.keys() <= _FORMAT_OPTIONS.keys():
            raise ValueError("Invalid SQL formatting profile fields.")
        overrides = {}
        for key, choice in fields.items():
            _FORMAT_OPTIONS[key].validate(choice)
            if choice != getattr(DEFAULT_FORMATTING, key):
                overrides[key] = choice
        if overrides:
            profiles[dialect] = overrides
    return profiles
