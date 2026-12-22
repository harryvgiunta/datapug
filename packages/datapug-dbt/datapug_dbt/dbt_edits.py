"""Model-aware dbt edits. Build reviewable file drafts, never execute dbt or SQL."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import chain, islice
from pathlib import Path

import yaml
from yaml.tokens import BlockEntryToken, FlowEntryToken, KeyToken, ScalarToken

from datapug_dbt.dbt import DbtError, _call, _expression_end, _JINJA_OPEN, _safe_root, _yaml
from datapug_dbt.dbt_create import project_file_destination
from datapug_dbt.dbt_files import (DbtFile, DbtFiles, DbtModel, _TREE_LIMIT, _RecoveryError, _rollback_files,
                              _same_entry, _save_bytes, file_revision)
from datapug_dbt.dbt_ignore import DbtIgnore
from datapug_dbt.dbt_index import _child, _yaml_document
from datapug.sql import SqlError, lex_sql, split_statements
from datapug_dbt.yaml_form import _string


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
                    occupied: Iterable[str] = (), guards: Mapping[str, DbtFile] | None = None) -> dict[str, DbtFile]:
    """Apply one reviewed bundle with optimistic revision checks and rollback, not crash atomicity."""
    project = DbtFiles(project.root)  # Configured model and excluded paths may have changed since review.
    ignored = DbtIgnore(project)
    pages = tuple(islice(occupied, _TREE_LIMIT + 1)) if any(d.new_model for d in drafts) else ()
    paths = {Path(d.path.casefold()) for d in drafts}
    if len(paths) != len(drafts) or any(parent in paths for path in paths for parent in path.parents):
        raise DbtError("Conflicting file destinations in the reviewed dbt changes.")

    identities = {}
    guards = guards or {}
    for relative, before in guards.items():
        if Path(relative.casefold()) in paths:
            raise DbtError(f'The read-only guard {relative} is also a write destination.')
        identities[relative] = project._identity(relative)
        if project.read(relative, missing=True) != before:
            raise DbtError(f'{relative} changed on disk. Review the changes again before applying.')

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
        identities[relative] = project._identity(relative)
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

    published = []
    created_dirs: dict[Path, os.stat_result] = {}
    try:
        for relative, data in writes.items():
            _safe_root(project.root)
            _make_parents(project.editable_path(relative).parent, created_dirs)
            published.append(project._publish(relative, originals[relative], outputs[relative], data, identities[relative]))
        for change in published:
            change.check(project)
        unchanged = ((p, v) for p, v in outputs.items() if p not in writes)
        for relative, before in chain(guards.items(), unchanged):
            expected = identities[relative]
            if (project.read(relative, missing=True) != before or
                    (expected is not None and not _same_entry(project.editable_path(relative), expected)) or
                    (expected is None and project._identity(relative) is not None)):
                raise DbtError(f'{relative} changed on disk during Apply.')
    except (DbtError, OSError) as exc:
        errors = _rollback_files(project, published)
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
        if isinstance(exc, _RecoveryError):
            raise DbtError(f'Apply failed: {exc}') from exc
        raise DbtError(f"Apply failed: {exc} No reviewed changes were left on disk.") from exc
    for change in published:
        change.finish()
    return outputs


def _append_yaml(text: str, node: yaml.Node, fragment: list | dict, newline: str) -> str:
    """Insert into one block/flow collection without emitting its existing members."""
    start, end = node.start_mark.index, node.end_mark.index
    if isinstance(node, yaml.CollectionNode) and node.flow_style:
        previous = None
        for token in yaml.scan(text, Loader=yaml.SafeLoader):
            if token.start_mark.index < start:
                continue
            if token.start_mark.index == end - 1:
                break
            previous = token
        pos = end - 1
        separator = '' if not node.value else ' ' if isinstance(previous, FlowEntryToken) else ', '
        insertion = separator + json.dumps(fragment, ensure_ascii=False)[1:-1]
    else:
        # Anchor/tag prefixes don't give the indentation of a compact mapping after a list dash.
        kind = BlockEntryToken if isinstance(node, yaml.SequenceNode) else KeyToken
        token = next(t for t in yaml.scan(text, Loader=yaml.SafeLoader) if t.start_mark.index >= start and isinstance(t, kind))
        indent = ' ' * token.start_mark.column
        fragment_text = yaml.safe_dump(fragment, sort_keys=False, allow_unicode=True, width=1000)
        lines = newline.join(indent + line for line in fragment_text.rstrip('\n').split('\n'))
        line_start = max(text.rfind('\n', 0, end), text.rfind('\r', 0, end)) + 1
        if text[line_start:end].strip() or end == len(text) and end != line_start:
            pos, insertion = end, newline + lines
        else:
            pos, insertion = line_start, lines + newline
    return text[:pos] + insertion + text[pos:]


def _replace_description(text: str, node: yaml.Node, description: str) -> str:
    if not isinstance(node, yaml.ScalarNode):
        raise DbtError('The description is not a scalar. Edit the YAML manually.')
    start, end = node.start_mark.index, node.end_mark.index
    spelling = _string(description)
    if start == end:  # `description:` without a value
        return text[:start] + ' ' + spelling + text[end:]
    # Scalar tokens exclude anchor/tag prefixes; a composed node can include them.
    token = next((t for t in yaml.scan(text, Loader=yaml.SafeLoader)
                  if isinstance(t, ScalarToken) and t.end_mark.index == end), None)
    if token is None:
        raise DbtError('The description has no editable scalar text. Edit the YAML manually.')
    start = token.start_mark.index
    if token.style == "'" and description.isprintable():
        spelling = "'" + description.replace("'", "''") + "'"
    elif token.style == '"':
        spelling = yaml.safe_dump(description, default_style='"', allow_unicode=True, width=2**31).rstrip('\n')
    elif token.style in ('|', '>'):
        raw = text[start:end]
        # Keep header comments and the separator after a block scalar, including CR-only files.
        header = re.match(r'[|>][0-9+-]*([^\r\n]*)', raw)
        assert header is not None
        spelling += header[1] + raw[len(raw.rstrip('\r\n')):]
    return text[:start] + spelling + text[end:]


def add_description(model: DbtModel, before: DbtFile, description: str) -> str:
    """Patch one description; refuse shared YAML aliases that would change other entries."""
    text = before.text
    newline = '\r\n' if '\r\n' in text else '\r' if '\r' in text else '\n'
    if not any(s and not s.startswith('#') for s in map(str.strip, text.splitlines())):
        text += (newline if text and not text.endswith(('\r', '\n')) else '') + 'version: 2' + newline
    data, root = _yaml_document(text, model.properties)
    items = data.get('models', [])
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise DbtError('Properties YAML models must be a list of mappings.')
    indices = [i for i, item in enumerate(items) if item.get('name') == model.name]
    if len(indices) > 1:
        raise DbtError(f'Multiple YAML entries describe {model.name!r}.')
    models = _child(root, 'models')
    updated = items.copy()
    if not indices:
        if model.version:
            raise DbtError("The model's version is no longer defined in the properties file.")
        entry = {'name': model.name, 'description': description}
        updated.append(entry)
        result = (_append_yaml(text, models, [entry], newline) if models is not None else
                  _append_yaml(text, root, {'models': [entry]}, newline))
    else:
        index, = indices
        entry = updated[index] = items[index].copy()
        if not isinstance(models, yaml.SequenceNode):
            raise DbtError('The YAML description shares an alias or would change unrelated data. Edit the YAML manually.')
        owner = models.value[index]
        if model.version:
            versions = entry.get('versions', [])
            if not isinstance(versions, list):
                raise DbtError('Properties YAML versions must be a list.')
            indices = [i for i, v in enumerate(versions) if isinstance(v, dict) and str(v.get('v')) == model.version]
            if len(indices) != 1:
                raise DbtError("The model's version is no longer defined in the properties file.")
            index, = indices
            version = versions[index].copy()
            entry['versions'] = versions.copy()
            entry['versions'][index] = version
            entry = version
            versions_node = _child(owner, 'versions')
            if not isinstance(versions_node, yaml.SequenceNode):
                raise DbtError('The YAML description shares an alias or would change unrelated data. Edit the YAML manually.')
            owner = versions_node.value[index]
        if entry.get('description') == description:
            return before.text
        entry['description'] = description
        scalar = _child(owner, 'description')
        result = (_replace_description(text, scalar, description) if scalar is not None else
                  _append_yaml(text, owner, {'description': description}, newline))
    if _yaml(result, Path(model.properties)) != {**data, 'models': updated}:
        raise DbtError('The YAML description shares an alias or would change unrelated data. Edit the YAML manually.')
    return result


def add_column_test(model: DbtModel, before: DbtFile, column: str, test_entry: str | dict) -> str:
    """Append one generic column data_test cleanly without disturbing unrelated YAML."""
    column = column.strip()
    if not column or any(ord(c) < 32 for c in column) or len(column) > 256:
        raise DbtError('Enter a valid column name for the test.')
    if isinstance(test_entry, str):
        test_entry = test_entry.strip()
        if not test_entry or any(ord(c) < 32 for c in test_entry):
            raise DbtError('Enter a valid generic test name.')
    elif not isinstance(test_entry, dict) or len(test_entry) != 1:
        raise DbtError('A parameterized column test must be a single-key mapping.')
    text = before.text
    newline = '\r\n' if '\r\n' in text else '\r' if '\r' in text else '\n'
    if not any(s and not s.startswith('#') for s in map(str.strip, text.splitlines())):
        text += (newline if text and not text.endswith(('\r', '\n')) else '') + 'version: 2' + newline
    data, root = _yaml_document(text, model.properties)
    items = data.get('models', [])
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise DbtError('Properties YAML models must be a list of mappings.')
    indices = [i for i, item in enumerate(items) if item.get('name') == model.name]
    if len(indices) > 1:
        raise DbtError(f'Multiple YAML entries describe {model.name!r}.')
    models = _child(root, 'models')
    updated = [dict(item) for item in items]
    new_col_entry = {'name': column, 'data_tests': [test_entry]}
    if not indices:
        if model.version:
            raise DbtError("The model's version is no longer defined in the properties file.")
        entry = {'name': model.name, 'columns': [new_col_entry]}
        updated.append(entry)
        result = (_append_yaml(text, models, [entry], newline) if models is not None else
                  _append_yaml(text, root, {'models': [entry]}, newline))
    else:
        idx, = indices
        entry = updated[idx] = dict(items[idx])
        if not isinstance(models, yaml.SequenceNode):
            raise DbtError('The YAML properties share an alias or would change unrelated data. Edit the YAML manually.')
        owner = models.value[idx]
        cols_raw = entry.get('columns')
        if cols_raw is None:
            entry['columns'] = [new_col_entry]
            result = _append_yaml(text, owner, {'columns': [new_col_entry]}, newline)
        else:
            if not isinstance(cols_raw, list) or any(not isinstance(c, dict) for c in cols_raw):
                raise DbtError('Properties YAML columns must be a list of mappings.')
            cols_node = _child(owner, 'columns')
            if not isinstance(cols_node, yaml.SequenceNode):
                raise DbtError('The YAML columns share an alias or would change unrelated data. Edit the YAML manually.')
            col_indices = [i for i, c in enumerate(cols_raw) if c.get('name') == column]
            if len(col_indices) > 1:
                raise DbtError(f'Multiple YAML column entries describe {column!r}.')
            updated_cols = [dict(c) for c in cols_raw]
            entry['columns'] = updated_cols
            if not col_indices:
                updated_cols.append(new_col_entry)
                result = _append_yaml(text, cols_node, [new_col_entry], newline)
            else:
                cidx, = col_indices
                col_entry = updated_cols[cidx] = dict(cols_raw[cidx])
                col_node = cols_node.value[cidx]
                key = 'data_tests' if 'data_tests' in col_entry else 'tests' if 'tests' in col_entry else 'data_tests'
                existing_tests = col_entry.get(key)
                if existing_tests is None:
                    col_entry[key] = [test_entry]
                    result = _append_yaml(text, col_node, {key: [test_entry]}, newline)
                else:
                    if not isinstance(existing_tests, list):
                        raise DbtError(f'Column {column!r} {key} must be a YAML list.')
                    if test_entry in existing_tests:
                        raise DbtError(f'Column {column!r} already declares this test.')
                    tests_node = _child(col_node, key)
                    if not isinstance(tests_node, yaml.SequenceNode):
                        raise DbtError('The YAML tests list shares an alias. Edit the YAML manually.')
                    col_entry[key] = [*existing_tests, test_entry]
                    result = _append_yaml(text, tests_node, [test_entry], newline)
    if _yaml(result, Path(model.properties)) != {**data, 'models': updated}:
        raise DbtError('The YAML edit shares an alias or would change unrelated data. Edit the YAML manually.')
    return result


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
