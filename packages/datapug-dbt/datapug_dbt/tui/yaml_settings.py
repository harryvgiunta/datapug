"""Project an immutable YAML draft into editable, path-addressed settings."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import PureWindowsPath

from datapug_dbt.yaml_form import YamlFormDocument, YamlPath


_Row = tuple[YamlPath, YamlPath, tuple[str, str, str]]
_CONTAINERS = {"mapping", "list"}
_SECTIONS = {"dbt_project": "Project", "profiles": "Profiles", "packages": "Packages",
             "package-lock": "Packages", "dependencies": "Dependencies", "selectors": "Selectors"}
_PROJECT_SETTINGS = {
    "model-paths": ("Folders", "Models"),
    "analysis-paths": ("Folders", "Analyses"),
    "test-paths": ("Folders", "Tests"),
    "seed-paths": ("Folders", "Seeds"),
    "macro-paths": ("Folders", "Macros"),
    "snapshot-paths": ("Folders", "Snapshots"),
    "docs-paths": ("Folders", "Documentation"),
    "asset-paths": ("Folders", "Assets"),
    "target-path": ("Folders", "Target"),
    "log-path": ("Folders", "Logs"),
    "packages-install-path": ("Folders", "Packages"),
    "clean-targets": ("Clean", "Folder"),
    "on-run-start": ("Hooks", "Run start"),
    "on-run-end": ("Hooks", "Run end"),
}
_TERMS = {
    "materialized": "Materialization", "config": "Configuration", "config-version": "Config version",
    "require-dbt-version": "Required dbt version", "vars": "Variables", "meta": "Metadata",
    "persist_docs": "Persist documentation", "docs": "Documentation", "pre-hook": "Pre-hook",
    "post-hook": "Post-hook", "dbname": "Database", "sql": "SQL", "url": "URL", "id": "ID",
}
_RESOURCES = {"sources": "Source", "tables": "Table", "models": "Model", "seeds": "Seed",
              "snapshots": "Snapshot", "columns": "Column"}
_OTHER_ITEMS = {"versions": "Version", "packages": "Package", "selectors": "Selector", "projects": "Project",
                "tests": "Test", "data_tests": "Data test", "unit_tests": "Unit test", "tags": "Tag"}
_IDENTIFIERS = ("name", "package", "project", "id", "alias", "identifier", "method", "input", "macro_namespace")


def _preview(value: str) -> str:
    # Escape only the one-line preview. Edits always read the original field.
    text = "".join(c if c.isprintable() else ascii(c)[1:-1] for c in value[:160])
    return (text + "…" if len(value) > 160 else text) or '""'


def _label(key: str) -> str:
    key = key.lstrip("+-")
    if key in _TERMS:
        return _TERMS[key]
    words = key.replace("-", " ").replace("_", " ").strip()
    return _preview(words[:1].upper() + words[1:])


def _join(section: str, title: str) -> str:
    return f"{section} / {title}" if section else title


def _letter(index: int) -> str:
    """Short sheet labels for otherwise indistinguishable groups: A, B, …, AA."""
    result = ""
    while index >= 0:
        index, digit = divmod(index, 26)
        result = chr(ord("A") + digit) + result
        index -= 1
    return result


def settings_rows(doc: YamlFormDocument, filename: str) -> Iterator[tuple[YamlPath, YamlPath, tuple[str, str, str]]]:
    """Yield selection, edit target and cells, in authored order within each section.

    A resource's name doubles as its selectable row. Blank values are reserved
    for adding to existing collections; never manufacture a path for a new item.
    """
    stem = PureWindowsPath(filename).stem.casefold()
    project = stem == "dbt_project"
    default = _SECTIONS.get(stem, "Settings")

    def fields(path: YamlPath, section: str, skip: YamlPath | None = None) -> Iterator[_Row]:
        children = doc.children(path)
        if not children:
            yield path, path, (section or default, "Add setting", "")
        for child in children:
            if child == skip:
                continue
            key = child[-1]
            assert isinstance(key, str)
            kind = doc.kind(child)
            group, label = section, _label(key)
            if project and not path and key in _PROJECT_SETTINGS:
                group, label = _PROJECT_SETTINGS[key]
            if kind == "mapping":
                # Unlike setting keys, model folders and profile/target names
                # are user identifiers. Keep their spelling and case intact.
                if project and path and path[0] in {"models", "seeds", "snapshots", "sources", "tests", "data_tests"}:
                    if not key.startswith(("+", "-")):
                        label = _preview(key)
                if stem == "profiles" and (not path or path[-1] == "outputs"):
                    label = _preview(key)
                yield from fields(child, _join(group, label))
            elif kind == "list":
                yield from entries(child, group, label)
            else:
                yield child, child, (group or default, label, _preview(doc.value(child)))

    def entries(path: YamlPath, section: str, label: str) -> Iterator[_Row]:
        children = doc.children(path)
        key = path[-1] if path and isinstance(path[-1], str) else ""
        # A project variable called `tables` isn't a source table collection.
        resource = _RESOURCES.get(key) if stem not in _SECTIONS else None
        noun = resource or _OTHER_ITEMS.get(key, "Item")
        group = _join(section, label) or default
        seen: dict[str, int] = {}
        has_scalar = False
        for index, item in enumerate(children):
            kind = doc.kind(item)
            if kind not in _CONTAINERS:
                # Legacy table names are scalars, not synthetic name fields.
                has_scalar = True
                owner, setting = (group, "Name") if resource else (section or default, label or "Value")
                yield item, item, (owner, setting, _preview(doc.value(item)))
                continue
            if kind == "list":
                yield from entries(item, group, f"Group {_letter(index)}")
                continue

            # Prefer a semantic identifier even if it occurs after other fields.
            # Do not use an arbitrary value (e.g. a password) as a section name.
            keys = doc.children(item)
            field = None
            candidates = ("name", "v") if key == "versions" else _IDENTIFIERS
            for candidate in candidates:
                target = (*item, candidate)
                if target in keys and doc.kind(target) not in _CONTAINERS:
                    field = target
                    break
            detail = group
            if field is not None:
                value = _preview(doc.value(field))
                count = seen.get(value, 0)
                seen[value] = count + 1
                suffix = f" ({_letter(count)})" if count else ""
                name = field[-1]
                assert isinstance(name, str)
                setting = "Version" if name == "v" else _label(name)
                selected = item if name in {"name", "v"} else field
                yield selected, field, (group + suffix, setting, value)
                if name == "v":
                    detail = _join(section, f"v{value}")
                elif section and key in {"tables", "columns"}:
                    detail = _join(section, value)
                elif noun != "Item":
                    detail = _join(section, f"{noun} {value}")
                else:
                    detail = _join(group, value)
                detail += suffix
            elif len(children) > 1:
                letter = _letter(index)
                detail = _join(group, f"Group {letter}") if noun == "Item" else _join(section, f"{noun} {letter}")
            yield from fields(item, detail, field)

        # Insert on a scalar already appends a sibling. Compound entries need
        # a separate target, as do named collections (including legacy tables).
        if resource or not has_scalar:
            if project and path == ("clean-targets",):
                yield path, path, (section, "Add folder", "")
            elif project and len(path) == 1 and key.endswith("-paths") and key in _PROJECT_SETTINGS:
                yield path, path, (section, f"Add {label.lower()} folder", "")
            else:
                yield path, path, (group, f"Add {noun.lower()}", "")

    kind = doc.kind(())
    if kind == "mapping":
        yield from fields((), "")
    elif kind == "list":
        yield from entries((), "", "")
    else:
        yield (), (), (default, "Value", _preview(doc.value(())))
