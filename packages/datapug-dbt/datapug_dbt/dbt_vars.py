"""Edit saved dbt variables and validate invocation-only overrides."""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from datapug_dbt.dbt import DbtError, _variable_owner, _yaml
from datapug_dbt.dbt_edits import DbtDraft, save_dbt_drafts
from datapug_dbt.dbt_files import DbtFile, DbtFiles

PROJECT_YAML = "dbt_project.yml"
VARS_YAML = "vars.yml"
_RUN_VARS_LIMIT = 8192  # Leave room for the remaining argv on Windows.


def _variable_mapping(text: str, label: str) -> dict:
    try:
        values = _yaml(text, Path(label))
    except (ValueError, OverflowError):
        raise DbtError(f"{label} must be a valid YAML mapping with no duplicate keys (e.g. {{lookback_days: 7}}).") from None
    if not all(isinstance(name, str) for name in values):
        raise DbtError(f"{label} variable names must be strings. Quote names that YAML treats as numbers or booleans.")
    return values


def validate_run_vars(text: str) -> str:
    """Return one argv value, preserving YAML scalars; omit the flag for no overrides."""
    if not text.strip():
        return ""
    try:
        too_large = len(text.encode("utf-8")) > _RUN_VARS_LIMIT
    except UnicodeError:
        raise DbtError("Variable overrides must be UTF-8 text.") from None
    if too_large:
        raise DbtError("Variable overrides exceed 8 KiB. Put larger values in your project's vars mapping.")
    return text if _variable_mapping(text, "Variable overrides") else ""


def _lf(text: str) -> str:
    # ruamel retains CR in comment tokens, which would double it on CRLF output.
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _round_trip(text: str) -> tuple[YAML, dict]:
    editor = YAML()
    editor.preserve_quotes = True
    editor.indent(mapping=2, sequence=4, offset=2)
    return editor, editor.load(_lf(text))


def _dump(editor: YAML, value: object) -> str:
    output = io.StringIO()
    editor.dump(value, output)
    return output.getvalue()


@dataclass(frozen=True)
class VariableBaseline:
    path: str
    owner: DbtFile = field(repr=False)
    other: DbtFile = field(repr=False)


def read_project_vars(project: DbtFiles) -> tuple[VariableBaseline, str]:
    primary = project.read(PROJECT_YAML)
    secondary = project.read(VARS_YAML, missing=True)
    try:
        config = _yaml(primary.text, Path(PROJECT_YAML))
        separate = _yaml(secondary.text, Path(VARS_YAML), allow_empty=True) if secondary.revision else None
    except DbtError as exc:
        raise DbtError(f"Cannot read variables: {exc} Fix the YAML in Files and reopen this screen.") from None
    path, _ = _variable_owner(config, separate)
    owner, other = (primary, secondary) if path == PROJECT_YAML else (secondary, primary)
    try:
        editor, config = _round_trip(owner.text)
        return VariableBaseline(path, owner, other), _dump(editor, (config or {}).get("vars", {}))
    except (YAMLError, RecursionError, TypeError, ValueError):
        raise DbtError(f"Cannot read variables from {path}. Fix the YAML in Files and reopen this screen.") from None


def _updated_variables(baseline: VariableBaseline, text: str) -> str:
    text = text if text.strip() else "{}"
    values = _variable_mapping(text, "Project variables")
    path, before = baseline.path, baseline.owner
    try:
        expected = _yaml(before.text, Path(path), allow_empty=path == VARS_YAML)
        if "vars" not in expected and not values:
            return before.text
        editor, config = _round_trip(before.text)
        if not expected and config is None:
            # An empty/comment-only vars.yml may already be the intended owner.
            prefix = _lf(before.text)
            if any(line.strip() and not line.lstrip().startswith("#") for line in prefix.splitlines()):
                raise ValueError("Expected an empty document")
            updated = prefix + ("\n" if prefix and not prefix.endswith("\n") else "")
            updated += _dump(editor, {"vars": editor.load(_lf(text))})
        else:
            config["vars"] = editor.load(_lf(text))
            updated = _dump(editor, config)
        if "\r\n" in before.text:
            updated = updated.replace("\n", "\r\n")
        expected["vars"] = values
        # Check the same YAML semantics used by dbt and the offline renderer, including aliases.
        if yaml.safe_dump(_yaml(updated, Path(path))) != yaml.safe_dump(expected):
            raise ValueError("Project YAML changed outside the requested edit")
    except (YAMLError, DbtError, RecursionError, TypeError, ValueError):
        raise DbtError(f"Cannot safely replace vars without changing other YAML values. Edit {path} directly.") from None
    return updated


def save_project_vars(project: DbtFiles, baseline: VariableBaseline, text: str) -> DbtFile:
    path, before = baseline.path, baseline.owner
    updated = _updated_variables(baseline, text)
    other = VARS_YAML if path == PROJECT_YAML else PROJECT_YAML
    return save_dbt_drafts(project, (DbtDraft(path, before, updated),), guards={other: baseline.other})[path]
