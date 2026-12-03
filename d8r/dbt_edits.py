"""Model-aware dbt edits. Build reviewable file drafts, never execute dbt or SQL."""
from __future__ import annotations

import io
import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import chain, islice
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from d8r.dbt import DbtError, _call, _expression_end, _JINJA_OPEN, _safe_root, _yaml
from d8r.dbt_create import project_file_destination
from d8r.dbt_files import DbtFile, DbtFiles, DbtModel, _TREE_LIMIT, _save_bytes, file_revision
from d8r.dbt_ignore import DbtIgnore
from d8r.sql import SqlError, lex_sql, split_statements


@dataclass(frozen=True)
class DbtDraft:
    path: str
    before: DbtFile
    text: str
    new_model: bool = False


def _make_parents(path: Path, created: dict[Path, os.stat_result]) -> None:
    if path.is_dir():
        return
    _make_parents(path.parent, created)
    path.mkdir()
    created[path] = path.stat()


def save_dbt_drafts(project: DbtFiles, drafts: tuple[DbtDraft, ...], *,
                    occupied: Iterable[str] = ()) -> dict[str, DbtFile]:
    """Apply one reviewed bundle with optimistic revision checks and rollback, not crash atomicity."""
    project = DbtFiles(project.root)  # Configured model and excluded paths may have changed since review.
    ignored = DbtIgnore(project)
    pages = tuple(islice(occupied, _TREE_LIMIT + 1)) if any(d.new_model for d in drafts) else ()
    paths = {Path(d.path.casefold()) for d in drafts}
    if len(paths) != len(drafts) or any(parent in paths for path in paths for parent in path.parents):
        raise DbtError("Conflicting file destinations in the reviewed dbt changes.")

    originals = {}
    outputs = {}
    writes = {}
    for draft in drafts:
        relative = draft.path
        path = project.editable_path(relative)
        if path.relative_to(project.root).as_posix() != relative:
            raise DbtError(f"Not a canonical project path: {relative}")
        if ignored.match_file(relative):
            raise DbtError(f"Project ignore rules exclude {relative}.")
        if draft.new_model:
            others = (d.path for d in drafts if d is not draft)
            if (draft.before != DbtFile("", "") or
                    project_file_destination(project, relative, model=True, occupied=chain(pages, others)) != relative):
                raise DbtError(f"Not a reviewed create-only model destination: {relative}")
        disk = project.read(relative, missing=True)
        if (disk.revision, disk.bom) != (draft.before.revision, draft.before.bom):
            raise DbtError(f"{relative} changed on disk. Review the changes again before applying.")
        # The editor's request-start text can be dirty. Roll back to the actual disk snapshot.
        originals[relative] = disk
        if disk.revision and draft.text == disk.text:
            outputs[relative] = disk
        else:
            writes[relative] = _save_bytes(draft.text, disk.bom)
            outputs[relative] = DbtFile(draft.text, file_revision(draft.text), disk.bom)

    published: dict[str, os.stat_result] = {}
    created_dirs: dict[Path, os.stat_result] = {}
    try:
        for relative, data in writes.items():
            _safe_root(project.root)
            _make_parents(project.editable_path(relative).parent, created_dirs)
            published[relative] = project._publish(relative, originals[relative], data)
        for relative, output in outputs.items():
            if project.read(relative) != output:
                raise DbtError(f"{relative} changed on disk during Apply.")
    except (DbtError, OSError) as exc:
        errors = []
        for relative, identity in reversed(published.items()):
            try:
                _safe_root(project.root)
                path = project.editable_path(relative)
                output, original = outputs[relative], originals[relative]
                if project.read(relative) != output or not os.path.samestat(path.stat(), identity):
                    raise DbtError("The published file changed externally.")
                if original.revision:
                    project._publish(relative, output, _save_bytes(original.text, original.bom), expected_identity=identity)
                else:
                    path.unlink()
            except (DbtError, OSError) as failure:
                errors.append(f"{relative}: {failure}")
        for directory, identity in reversed(created_dirs.items()):
            try:
                _safe_root(project.root)
                project._path(directory.relative_to(project.root).as_posix())
                if not os.path.samestat(directory.stat(), identity):
                    raise DbtError("The created directory changed externally.")
                directory.rmdir()
            except FileNotFoundError:
                continue
            except (DbtError, OSError) as failure:
                errors.append(f"{directory.relative_to(project.root)}: {failure}")
        if errors:
            raise DbtError(f"Apply failed: {exc} Rollback incomplete; inspect: " + "; ".join(errors)) from exc
        raise DbtError(f"Apply failed: {exc} No reviewed changes were left on disk.") from exc
    return outputs


def add_description(model: DbtModel, before: DbtFile, description: str) -> str:
    """Round-trip YAML while preserving unrelated keys, comments and formatting conventions."""
    if before.revision or before.text:
        _yaml(before.text, Path(model.properties))
    editor = YAML()
    editor.preserve_quotes = True
    editor.indent(mapping=2, sequence=4, offset=2)
    editor.line_break = "\r\n" if "\r\n" in before.text else "\n"
    try:
        data = editor.load(before.text) if before.text else {"version": 2, "models": []}
        items = data.setdefault("models", [])
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise DbtError("Properties YAML models must be a list of mappings.")
        entries = [item for item in items if item.get("name") == model.name]
        if len(entries) > 1:
            raise DbtError(f"Multiple YAML entries describe {model.name!r}.")
        if entries:
            entry = entries[0]
        else:
            entry = {"name": model.name}
            items.append(entry)
        if model.version:
            versions = [item for item in entry.get("versions", []) if isinstance(item, dict)
                        and str(item.get("v")) == model.version]
            if len(versions) != 1:
                raise DbtError("The model's version is no longer defined in the properties file.")
            entry = versions[0]
        if entry.get("description") == description:
            return before.text
        entry["description"] = description
        output = io.StringIO()
        editor.dump(data, output)
        result = output.getvalue()
        # Shared YAML aliases must not change an unrelated model's description.
        old = _yaml(before.text, Path(model.properties)) if before.text else {"version": 2, "models": []}
        updated = _yaml(result, Path(model.properties))
        expected = json.loads(json.dumps(old, default=str))  # detach YAML aliases
        expected_items = expected.setdefault("models", [])
        expected_entry = next((item for item in expected_items if item.get("name") == model.name), None)
        if expected_entry is None:
            expected_entry = {"name": model.name}
            expected_items.append(expected_entry)
        if model.version:
            expected_entry = next(item for item in expected_entry["versions"] if str(item.get("v")) == model.version)
        expected_entry["description"] = description
        if json.loads(json.dumps(updated, default=str)) != expected:
            raise DbtError("The YAML description shares an alias or would change unrelated data. Edit the YAML manually.")
        return result
    except (YAMLError, RecursionError, TypeError, StopIteration) as exc:
        raise DbtError("Cannot safely update this YAML description. Edit the YAML manually.") from exc


def model_ref(model: DbtModel) -> str:
    version = f", version={model.version!r}" if model.version else ""
    return "{{ ref(" + repr(model.name) + version + ") }}"


def singular_test(text: str, model: DbtModel, package: str, *, dialect: str = "postgres") -> str:
    """Check the draft references this model and has the shape of one read query."""
    if not isinstance(text, str) or not text.strip() or len(text) > 32_000 or "\0" in text:
        raise DbtError("Each test needs nonempty SQL of at most 32,000 characters.")
    chunks = []
    offset = 0
    found = False
    while match := _JINJA_OPEN.search(text, offset):
        if match[0] != "{{":
            raise DbtError("A generated test must use literal ref(), source() and config() calls, not Jinja blocks.")
        end = _expression_end(text, match.end())
        kind, args, kwargs = _call(text[match.end():end])
        name_matches = args in ([model.name], [package, model.name])
        version = kwargs.get("v", kwargs.get("version", ""))
        if kind == "ref" and name_matches and str(version) == model.version:
            found = True
        chunks.extend((text[offset:match.start()], "" if kind == "config" else "dbt_relation"))
        offset = end + 2
    chunks.append(text[offset:])
    if not found:
        raise DbtError(f"Each singular data test must reference {model_ref(model)}.")
    native = "".join(chunks)
    try:
        statements = split_statements(native, dialect=dialect)
        first = next((token for token in lex_sql(native, dialect=dialect)
                      if token.kind not in {"comment", "whitespace"}), None)
    except SqlError as exc:
        raise DbtError(str(exc)) from exc
    if len(statements) != 1 or first is None or first.text.upper() not in {"SELECT", "WITH"}:
        raise DbtError("Each singular data test must be one SELECT/WITH query returning failing rows.")
    return text.rstrip().removesuffix(";").rstrip() + "\n"
