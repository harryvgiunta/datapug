"""Author bounded dbt unit fixtures and locate named tests without rendering YAML or SQL."""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from datapug_dbt.dbt import DbtError, _relative
from datapug_dbt.dbt_create import _MODEL_NAME
from datapug_dbt.dbt_index import _yaml_document, _yaml_value, template_calls


def _name(value: object) -> str:
    if not isinstance(value, str) or not _MODEL_NAME.fullmatch(value):
        raise DbtError("Use letters, digits and underscores for the model and unit test names.")
    return value


def unit_test_path(model_path: str, name: str) -> str:
    return _relative(model_path).with_name(f"{Path(model_path).stem}__{_name(name)}.yml").as_posix()


def _rows(value: object) -> None:
    if not isinstance(value, list) or len(value) > 1000:
        raise DbtError("Fixture rows must be a list of at most 1,000 mappings.")
    for row in value:
        if not isinstance(row, dict) or not 0 < len(row) <= 256:
            raise DbtError("Each fixture row needs between 1 and 256 named columns.")
        for column, cell in row.items():
            if not isinstance(column, str) or not column.isprintable() or not 0 < len(column) <= 256:
                raise DbtError("Use nonempty column names in fixture rows.")
            if cell is None or type(cell) in (bool, int) or type(cell) is float and math.isfinite(cell):
                continue
            if not isinstance(cell, str) or len(cell) > 8192 or '\0' in cell:
                raise DbtError("Use scalar values in fixture rows. Quote strings, including dates, explicitly.")


def _input(value: object) -> tuple:
    if value == 'this':
        return ('this',)
    if isinstance(value, str) and 0 < len(value) <= 512:
        expression = '{{ ' + value + ' }}'
        calls = template_calls(expression, strict=True)
        if (len(calls) == 1 and calls[0].standalone and not calls[0].dynamic and calls[0].tag_start == 0
                and calls[0].tag_end == len(expression)):
            call = calls[0]
            return (call.kind, call.args, tuple(sorted(call.kwargs.items())))
    raise DbtError("Each given input must name a literal ref(...), source(...), or this.")


def render_unit_test(model: str, name: str, given: list[dict], expect: dict, *, version: str | int | float | None = None) -> str:
    entry: dict[str, Any] = {'name': _name(name), 'model': _name(model)}
    if version is not None:
        entry['versions'] = {'include': [version]}
    if not isinstance(given, list) or len(given) > 128:
        raise DbtError("Given must be a list of at most 128 inputs.")
    seen = set()
    for fixture in given:
        if not isinstance(fixture, dict) or fixture.keys() != {'input', 'rows'}:
            raise DbtError("Each given fixture needs an input and rows.")
        identity = _input(fixture['input'])
        if identity in seen:
            raise DbtError("Give each fixture input only once.")
        seen.add(identity)
        _rows(fixture['rows'])
    if not isinstance(expect, dict) or expect.keys() != {'rows'}:
        raise DbtError("Expect must be a mapping with rows.")
    _rows(expect['rows'])
    entry.update(given=given, expect=expect)
    result = yaml.safe_dump({'version': 2, 'unit_tests': [entry]}, sort_keys=False, allow_unicode=True)
    if len(result) > 128_000:
        raise DbtError("Unit test fixtures exceed the 128,000 character limit.")
    return result


def fixture_yaml(text: str, label: str):
    if len(text) > 64_000:
        raise DbtError(f"{label} exceeds the 64,000 character limit.")
    return _yaml_value(text, label)[0]


def _field(node: yaml.Node | None, name: str) -> yaml.Node | None:
    if isinstance(node, yaml.MappingNode):
        matches = [(k, v) for k, v in node.value if isinstance(k, yaml.ScalarNode) and k.value == name]
        if len(matches) == 1:
            key, value = matches[0]
            if key.end_mark.index <= value.start_mark.index < node.end_mark.index:
                return value
    return None


@dataclass(frozen=True)
class UnitEntry:
    model: str
    name: str
    row: int
    last_row: int


def _entries(document: yaml.Node | None):
    group = _field(document, 'unit_tests')
    if not isinstance(group, yaml.SequenceNode):
        return
    for item in group.value:
        name, model = _field(item, 'name'), _field(item, 'model')
        if not (isinstance(name, yaml.ScalarNode) and isinstance(model, yaml.ScalarNode)):
            continue
        if not group.start_mark.index <= item.start_mark.index <= name.start_mark.index < item.end_mark.index <= group.end_mark.index:
            continue
        # Block containers may end at the indentation of the next top-level field.
        last = item.end_mark.line - (item.end_mark.column <= item.start_mark.column)
        last = max(last, item.start_mark.line)
        yield UnitEntry(model.value, name.value, name.start_mark.line, last), item.start_mark.line


def unit_test_anchor(document: yaml.Node | None, model: object, name: object) -> int | None:
    matches = [item.row for item, _ in _entries(document) if (item.model, item.name) == (model, name)]
    return matches[0] if len(matches) == 1 else None


def unit_test_at_cursor(text: str, path: str, row: int) -> UnitEntry:
    _, doc = _yaml_document(text, path)
    entries = list(_entries(doc))
    for i, (entry, start) in enumerate(entries):
        if start <= row <= entry.last_row and (i + 1 == len(entries) or row < entries[i + 1][1]):
            if unit_test_anchor(doc, entry.model, entry.name) == entry.row:
                return entry
            break
    raise DbtError("Place the cursor inside a uniquely named unit_tests entry.")


def unit_test_selector(package: str, path: str, entry: UnitEntry) -> str:
    relative = _relative(path)
    if any(not part.replace('_', '').replace('-', '').replace('.', '').isalnum() for part in relative.parts):
        raise DbtError("This YAML path contains characters with special meaning to dbt selectors.")
    fqn = '.'.join((_name(package), *relative.parts[1:-1], _name(entry.model), _name(entry.name)))
    return f"unit_test:{package}.{entry.name},path:{relative.as_posix()},fqn:{fqn}"
