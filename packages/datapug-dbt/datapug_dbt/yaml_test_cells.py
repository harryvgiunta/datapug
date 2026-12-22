"""Plain cells for dbt tests. Only the form's original flow text is parsed as YAML.

The first item for Accepted values is CSV, for Relationships it's model.column.
Other items are settings, e.g. ``config.severity=warn; arguments.limit=5``.
Double-quote a CSV field to protect punctuation or force text; double an inner
quote. Edits overlay the original settings, never implicitly deleting keys.
"""
from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from datapug_dbt.yaml_form import YamlFormDocument, YamlFormError, YamlPath, _string, _typed

if TYPE_CHECKING:
    from datapug_dbt.dbt_generic_tests import GenericTest

_LABELS = {"not_null": "Not null", "unique": "Unique", "accepted_values": "Accepted values",
           "relationships": "Relationships"}
TEST_NAMES: tuple[str, ...] = tuple(_LABELS.values())
_PRIMARY = {"accepted_values": ("values",), "relationships": ("to", "field")}
_NAME = r"[A-Za-z_]\w*"
_KEY = re.compile(rf"{_NAME}(?:\.{_NAME})?")
_REF = re.compile(r'''\s*(?P<braces>\{\{\s*)?ref\s*\(\s*(['"])(?P<model>[A-Za-z_]\w*)\2\s*\)(?(braces)\s*\}\})\s*''')
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_FIELD = re.compile(r' *+("(?:[^"]|"")*" *|[^",;]*+)([,;]|\Z)')
_SETTING = re.compile(rf" *({_KEY.pattern}) *=")
_FIELDS = "Edit in Fields"


def _read(options: str) -> dict[str, Any]:
    if not options:
        return {}
    # Use the bounded form parser and its detached, ordered, typed model.
    # In particular, True, 1, 1.0 and "1" must stay distinct.
    doc = YamlFormDocument(options)
    if doc.kind(()) != "mapping" or doc._comments:
        raise YamlFormError("Edit these test options in Fields.")
    return doc._model()


def _flow(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_string(k)}: {_flow(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_flow, value)) + "]"
    return _typed(*value)[1]


def _kind(text: str) -> str:
    if text.lower() in ("true", "false"):
        return "boolean"
    if text.lower() == "null":
        return "null"
    if _NUMBER.fullmatch(text):
        return "integer" if re.fullmatch(r"-?[0-9]+", text) else "number"
    return "text"


def _quote(text: str) -> bool:
    return (not text or text != text.strip() or any(c in text for c in ',;"{}[]')
            or ": " in text or text.startswith("'") or text.endswith("'"))


def _csv(values: list) -> str:
    fields = []
    for value in values:
        if not isinstance(value, tuple) or not value[1].isprintable():
            raise YamlFormError(_FIELDS)
        kind, text = value
        if kind == "text" and (_quote(text) or _kind(text) != "text"):
            text = '"' + text.replace('"', '""') + '"'
        fields.append(text)
    if not fields:
        raise YamlFormError(_FIELDS)
    return ", ".join(fields)


def _arguments(name: str, data: dict) -> dict:
    if "arguments" not in data:
        return data
    args = data["arguments"]
    if not isinstance(args, dict) or any(key in data for key in _PRIMARY.get(name, ())):
        raise YamlFormError(_FIELDS)
    return args


def _relationship(args: dict) -> re.Match:
    to, field = args.get("to"), args.get("field")
    if (isinstance(to, tuple) and isinstance(field, tuple) and to[0] == field[0] == "text"
            and re.fullmatch(_NAME, field[1]) and (match := _REF.fullmatch(to[1]))):
        return match
    raise YamlFormError(_FIELDS)


def _display(name: str, data: dict) -> str:
    if not data:
        return ""
    args = _arguments(name, data)
    items = []
    if name == "accepted_values":
        if not isinstance(args.get("values"), list):
            raise YamlFormError(_FIELDS)
        items.append(_csv(args["values"]))
    elif name == "relationships":
        items.append(f"{_relationship(args)['model']}.{args['field'][1]}")

    def settings(group: dict, prefix: str = "") -> None:
        for key, value in group.items():
            if group is args and key in _PRIMARY.get(name, ()):
                continue
            if not re.fullmatch(_NAME, key):
                raise YamlFormError(_FIELDS)
            if not prefix and key in ("arguments", "config"):
                if not isinstance(value, dict):
                    raise YamlFormError(_FIELDS)
                settings(value, key + ".")
            else:
                items.append(f"{prefix}{key}={_csv(value if isinstance(value, list) else [value])}")

    settings(data)
    return "; ".join(items)


def _unsupported(data: dict) -> str:
    keys = []
    for key, value in data.items():
        if re.fullmatch(_NAME, key):
            if isinstance(value, dict) and value:
                keys.extend(f"{key}.{k}" for k in value if re.fullmatch(_NAME, k))
            else:
                keys.append(key)
    return _FIELDS + (": " + ", ".join(keys) if keys else "")


def display_test(name: str, options: str) -> tuple[str, str]:
    """Convert a test_values() pair into a label and one editable plain cell."""
    label = _LABELS.get(name, name)
    try:
        data = _read(options)
    except YamlFormError:
        return label, _FIELDS
    try:
        return label, _display(name, data)
    except YamlFormError:
        return label, _unsupported(data)


def _parse(text: str, primary: bool = False) -> Iterator[tuple[str, list[tuple[str, str]]]]:
    """Scan one CSV record per setting, retaining whether fields were quoted."""
    if not text.isprintable():
        raise YamlFormError("Enter a single line of options.")
    pos = 0
    seen = set()
    while True:
        key = ""
        if not primary:
            setting = _SETTING.match(text, pos)
            if not setting:
                raise YamlFormError("Enter setting=value pairs separated by semicolons, or use Fields.")
            key = setting[1]
            if key in seen:
                raise YamlFormError("Enter each setting only once.")
            seen.add(key)
            pos = setting.end()
        primary = False
        values = []
        while True:
            field = _FIELD.match(text, pos)
            if not field or not (raw := field[1].strip()):
                raise YamlFormError('Enter a value after each separator. Use double quotes for text like "a,b".')
            if raw.startswith('"'):
                values.append(("text", raw[1:-1].replace('""', '"')))
            elif _quote(raw):
                raise YamlFormError("Enter plain values, or double-quote text containing punctuation.")
            else:
                values.append((_kind(raw), raw))
            pos = field.end()
            if field[2] != ",":
                break
        yield key, values
        if not field[2]:
            return


def accepted_value_strings(text: str) -> list[str]:
    """Read one CSV record for the built-in column dialog, keeping all values as strings."""
    records = _parse(text, primary=True)
    _, values = next(records)
    if next(records, None) is not None:
        raise YamlFormError('Enter only comma-separated values. Double-quote text containing semicolons.')
    return [value for _, value in values]


def raw_test_name(name: str) -> str:
    name = name.strip()
    return next((key for key, label in _LABELS.items() if label.casefold() == name.casefold()), name)


def test_choices(tests: Mapping[str, GenericTest], column: bool) -> tuple[str, ...]:
    """Use a project's signature for a built-in override, never a second menu entry."""
    names = [label for key, label in _LABELS.items()
             if (tests[key].applies_to(column) if key in tests else column)]
    names.extend(key for key, test in tests.items()
                 if key not in _LABELS and test.applies_to(column) and raw_test_name(key) == key)
    return tuple(names)


def edit_test(name: str, options: str, original: tuple[str, str] | None = None, *,
              tests: Mapping[str, GenericTest] | None = None, column: bool = True) -> tuple[str, str]:
    """Return put_test() arguments. An unchanged cell must keep the exact flow text."""
    raw = raw_test_name(name)
    if original and name.strip() == _LABELS.get(original[0], original[0]):
        raw = original[0]
    if not _KEY.fullmatch(raw):
        raise YamlFormError("Choose a test or enter a name like package.test_name.")
    test = tests.get(raw) if tests else None
    data = _read(original[1]) if original else {}

    def checked(flow: str) -> tuple[str, str]:
        if test and (raw, flow) != original:
            if not test.applies_to(column):
                raise YamlFormError('Choose a column test.' if column else 'Choose a model-level test.')
            args = _arguments(raw, data)
            missing = [f'arguments.{key}' for key in test.required if key not in args]
            if missing:
                raise YamlFormError('Required in Details: ' + ', '.join(missing))
        return raw, flow

    if original:
        try:
            before = _display(original[0], data)
        except YamlFormError:
            if options != _unsupported(data):
                raise YamlFormError("Edit these complex test options in Fields.") from None
            return checked(original[1])
        if options == before:
            return checked(original[1])
        if data and _PRIMARY.get(raw) != _PRIMARY.get(original[0]):
            raise YamlFormError("Rename the test separately, or edit its settings in Fields.")
    if not options.strip():
        if raw in _PRIMARY:
            raise YamlFormError("Enter comma-separated values." if raw == "accepted_values" else "Enter model.column.")
        if data:
            raise YamlFormError("Remove existing settings in Fields.")
        return checked("")

    if raw in _PRIMARY and not data:
        data["arguments"] = {}
    args = _arguments(raw, data)
    declared = (*test.required, *test.optional) if test else ()
    legacy = args is data and any(key in data for key in declared)
    assigned = set()
    for key, values in _parse(options, raw in _PRIMARY):
        if not key:
            if raw == "accepted_values":
                args["values"] = values
            else:
                target = values[0][1]
                if len(values) != 1 or not re.fullmatch(rf"{_NAME}\.{_NAME}", target):
                    raise YamlFormError("Enter model.column, for example customers.id.")
                model, target_column = target.split(".")
                to = f"ref('{model}')"
                if "to" in args:
                    match = _relationship(args)
                    start, end = match.span("model")
                    to = match.string[:start] + model + match.string[end:]
                args.update(to=("text", to), field=("text", target_column))
            continue
        group, _, field = key.rpartition(".")
        if group not in ("", "config", "arguments") or (not group and field in ("config", "arguments")):
            raise YamlFormError("Use setting=value, arguments.setting=value or config.setting=value.")
        if group != "config" and field in _PRIMARY.get(raw, ()):
            raise YamlFormError("Enter the main test value only once, before its settings.")
        if group == "arguments" and raw in _PRIMARY and args is data:
            raise YamlFormError("This test uses top-level arguments. Omit the arguments. prefix.")
        if field in declared and group != 'config':
            if not group and not legacy:
                group = 'arguments'
            if field in assigned or (legacy and group == 'arguments'):
                raise YamlFormError('Enter each argument once, using the existing argument style.')
            assigned.add(field)
        owner = data.setdefault(group, {}) if group else data
        old = owner.get(field)
        if isinstance(old, list) or (old is None and group == 'arguments' and field in declared and len(values) > 1):
            owner[field] = values
        elif len(values) != 1:
            raise YamlFormError("Enter one value per setting. Double-quote text containing commas.")
        elif old and old[0] != values[0][0]:
            raise YamlFormError(f"Keep {key} as {old[0]}, or change its type in Fields.")
        else:
            owner[field] = values[0]
    return checked(_flow(data))


def named_items(doc: YamlFormDocument, collection: YamlPath, key: str = 'name') -> Iterator[tuple[YamlPath, str]]:
    if collection in doc.children(collection[:-1]) and doc.kind(collection) == 'list':
        for path in doc.children(collection):
            field = (*path, key)
            if field in doc.children(path) and doc.kind(field) in {'text', 'integer'}:
                yield path, doc.value(field)


def sheet_resources(doc: YamlFormDocument) -> Iterator[tuple[YamlPath, str]]:
    """Full names, never truncated cell previews. Labels need not be unique."""
    for group in ('models', 'seeds', 'snapshots'):
        for path, model in named_items(doc, (group,)):
            yield path, model
            for version, number in named_items(doc, (*path, 'versions'), 'v'):
                yield version, f'{model} v{number}'
    for source, prefix in named_items(doc, ('sources',)):
        for table, name in named_items(doc, (*source, 'tables')):
            yield table, f'{prefix}.{name}'


def test_collection(doc: YamlFormDocument, owner: YamlPath) -> YamlPath:
    keys = doc.children(owner)
    key = 'tests' if (*owner, 'tests') in keys and (*owner, 'data_tests') not in keys else 'data_tests'
    return (*owner, key)


def append_test_row(doc: YamlFormDocument, model: str, column: str, name: str, details: str, *,
                    tests: Mapping[str, GenericTest], explicit: bool = True) -> tuple[str, YamlPath]:
    """Resolve one sheet row and stage any new column together with its first test."""
    matches = [path for path, label in sheet_resources(doc) if label == model] if model.strip() else []
    if len(matches) != 1:
        raise YamlFormError('Choose one unambiguous model, version or source table in this file.')
    owner, = matches
    raw = raw_test_name(name)
    if not explicit and raw and raw not in _LABELS and raw not in tests:
        # A partial suggestion can itself be a legal custom test. Enter disambiguates it.
        query = raw.casefold().replace(' ', '_')
        if any(query in key.casefold() for key in _LABELS) or any(query in key.casefold() for key in tests):
            raise YamlFormError('Finish typing the test or press Enter to use this name.')
    if not column and raw in _LABELS and raw not in tests:
        raise YamlFormError('Enter a column for this test.')
    pair = edit_test(name, details, tests=tests, column=bool(column))
    if column:
        collection = (*owner, 'columns')
        columns = [path for path, label in named_items(doc, collection) if label == column]
        if len(columns) > 1:
            raise YamlFormError('This column is ambiguous. Select its existing row instead.')
        if columns:
            owner, = columns
        else:
            text, owner = doc.append_named_item(collection, column)
            doc = YamlFormDocument(text)
    keys = doc.children(owner)
    if (*owner, 'tests') in keys and (*owner, 'data_tests') in keys:
        raise YamlFormError('Both tests and data_tests are present. Select an existing test row instead.')
    return doc.put_test(test_collection(doc, owner), *pair)


def table_details(value: str) -> str:
    """A physical identifier, or named source-table fields (always literal text)."""
    if not value.strip():
        return ""
    details = {}
    plain = "=" not in value or value.lstrip().startswith('"')
    for key, values in _parse(value, primary=plain):
        key = key or "identifier"
        if key in details:
            raise YamlFormError("Enter each table field only once.")
        if key not in ("identifier", "description", "loaded_at_field"):
            raise YamlFormError("Use identifier, description or loaded_at_field. Enter the table name separately.")
        if len(values) != 1 or not values[0][1].strip():
            raise YamlFormError("Enter one nonempty value per table field. Double-quote text containing commas.")
        details[key] = ("text", values[0][1])
    return _flow(details)
