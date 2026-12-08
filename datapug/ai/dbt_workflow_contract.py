"""Provider-visible dbt payload schemas and bounded, actionable shape validation."""
from __future__ import annotations

import math

from datapug.dbt import DbtError


_NAME = {"type": "string", "minLength": 1, "maxLength": 1024}
_TEXT = {"type": "string", "maxLength": 128_000}
_NAMES = {"type": "array", "items": _NAME, "maxItems": 256, "uniqueItems": True}


def _object(properties: dict, required: tuple[str, ...]) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def _kind(name: str) -> dict:
    return {"type": "string", "enum": [name]}


_FILE = {"path": _NAME, "action": {"type": "string", "enum": ["create", "modify"]}}
MODEL_PLAN = _object({
    "kind": _kind("model"), **_FILE, "name": _NAME, "layer": _NAME, "grain": _NAME,
    "keys": _NAMES, "non_null": _NAMES, "materialization": _NAME, "depends_on": _NAMES,
    "columns": {**_NAMES, "minItems": 1},
    "schema_path": {**_NAME, "description": "Links this model to one planned properties file. Several models may share it."},
    "warnings": _NAMES, "drops": _NAMES,
    "renames": {"type": "object", "additionalProperties": _NAME, "maxProperties": 256},
    "grain_change": {"type": "boolean"}, "protected_changes": {"type": "boolean"},
}, ("kind", "path", "action", "name", "layer", "grain", "keys", "materialization", "depends_on", "columns", "schema_path", "warnings"))
PROPERTY_PLAN = _object({"kind": _kind("properties"), **_FILE}, ("kind", "path", "action"))
SOURCE_PLAN = _object({"kind": _kind("source"), **_FILE}, ("kind", "path", "action"))
PLAN_SCHEMA = _object({
    "files": {"type": "array", "minItems": 1, "maxItems": 64,
              "description": "One entry per physical file path, including each shared YAML file only once.",
              "items": {"anyOf": [MODEL_PLAN, PROPERTY_PLAN, SOURCE_PLAN]}},
    "sources": {"type": "array", "maxItems": 64, "items": _object({
        "path": _NAME, "schema": _NAME, "table": _NAME, "catalog": _NAME,
    }, ("path", "schema", "table"))},
}, ("files",))

_TESTS = {"type": "array", "maxItems": 128, "items": {"anyOf": [
    _NAME, {"type": "object", "minProperties": 1, "maxProperties": 1},
]}}
_COLUMNS = {"type": "array", "minItems": 1, "maxItems": 256, "items": _object({
    "name": _NAME, "description": _TEXT, "data_type": _NAME, "tests": _TESTS, "data_tests": _TESTS,
}, ("name",))}
EDITS_SCHEMA = {"type": "array", "minItems": 1, "maxItems": 128, "items": {"type": "object", "anyOf": [
    _object({"kind": _kind("source"), "schema": _NAME, "table": _NAME, "columns": _COLUMNS},
            ("kind", "schema", "table", "columns")),
    _object({"kind": _kind("model"), "path": _NAME, "sql": {**_TEXT, "minLength": 1}}, ("kind", "path", "sql")),
    _object({"kind": _kind("model"), "path": _NAME, "edits": {
        "type": "array", "minItems": 1, "maxItems": 64, "items": _object({
            "old_text": {**_TEXT, "minLength": 1}, "new_text": _TEXT,
        }, ("old_text", "new_text")),
    }}, ("kind", "path", "edits")),
    _object({"kind": _kind("properties"), "model": _NAME, "columns": _COLUMNS}, ("kind", "model", "columns")),
]}}


def _shape(value, schema: dict, path: str) -> str | None:
    if choices := schema.get("anyOf"):
        if isinstance(value, dict) and "kind" in value:
            matching = [choice for choice in choices if value["kind"] in
                        choice.get("properties", {}).get("kind", {}).get("enum", ())]
            choices = matching or choices
            choices = sorted(choices, key=lambda choice: len(set(choice.get("required", ())) - value.keys()))
        errors = []
        for choice in choices:
            error = _shape(value, choice, path)
            if error is None:
                return None
            errors.append(error)
        return errors[0]
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            return f"{path}: supply an object, not a JSON-encoded string or another value."
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        unknown = value.keys() - properties.keys()
        if unknown and extra is False:
            names = ", ".join(repr(key[:80]) for key in sorted(unknown)[:8])
            allowed = ", ".join(properties)
            hint = (" List this YAML path once with only kind, path and action; each model links to it through schema_path."
                    if value.get("kind") in {"properties", "source"} and path.startswith("plan.files[") else "")
            return f"{path}: unexpected field(s) {names}. Allowed fields: {allowed}.{hint}"
        missing = set(schema.get("required", ())) - value.keys()
        if missing:
            return f"{path}: missing required field(s): {', '.join(sorted(missing))}."
        if not schema.get("minProperties", 0) <= len(value) <= schema.get("maxProperties", 12000):
            return f"{path}: object has too many or too few fields."
        for key, item in value.items():
            child = properties.get(key, extra)
            if isinstance(child, dict) and (error := _shape(item, child, f"{path}.{key}")):
                return error
    elif kind == "array":
        if not isinstance(value, list):
            return f"{path}: supply an array, not a JSON-encoded string or another value."
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 12000):
            return f"{path}: expected {schema.get('minItems', 0)}–{schema.get('maxItems', 12000)} items."
        if schema.get("uniqueItems") and all(isinstance(item, str) for item in value) and len(set(value)) != len(value):
            return f"{path}: duplicate names are not allowed."
        for index, item in enumerate(value):
            if error := _shape(item, schema.get("items", {}), f"{path}[{index}]"):
                return error
    elif kind == "string":
        if not isinstance(value, str):
            return f"{path}: expected a string."
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 128_000):
            return f"{path}: text is empty or exceeds its length limit."
    elif kind == "boolean" and type(value) is not bool:
        return f"{path}: expected true or false."
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: expected one of {', '.join(map(str, schema['enum']))}."
    return None


def workflow_payload(value, schema: dict, path: str):
    """Validate bounded JSON data before any project reads or proposal mutation."""
    pending = [(value, 0)]
    count = size = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if depth > 16 or count > 12_000:
            raise DbtError(f"{path}: workflow data exceeds its structure budget.")
        if isinstance(item, dict):
            if any(not isinstance(key, str) for key in item):
                raise DbtError(f"{path}: object field names must be strings.")
            size += sum(len(key) for key in item)
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
        elif isinstance(item, str):
            size += len(item)
        elif item is not None and (type(item) not in {bool, int, float} or type(item) is float and not math.isfinite(item)):
            raise DbtError(f"{path}: use finite JSON values only.")
        if size > 128_000:
            raise DbtError(f"{path}: workflow data exceeds its 128,000-character budget.")
    if error := _shape(value, schema, path):
        raise DbtError(error)
    return value
