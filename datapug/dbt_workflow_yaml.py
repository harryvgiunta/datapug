"""Bounded, lossless dbt column/property merges for reviewed workflow drafts."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any, NoReturn, cast

import yaml
from yaml.tokens import BlockEntryToken, FlowEntryToken

from datapug.dbt import DbtError
from datapug.dbt_edits import _append_yaml, _replace_description
from datapug.dbt_files import _FILE_LIMIT
from datapug.dbt_index import _child, _yaml_document
from datapug.dbt_source_edits import _empty_document, _name

_LIMIT = 512
_NODE_LIMIT = 32768
_TEST_NAME = re.compile(r'[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)?\Z')


def _fail(message: str) -> NoReturn:
    raise DbtError(message + ' Edit the properties YAML manually.')


def _bounded(value: object) -> None:
    """Check incoming JSON-shaped values before copying, dumping or comparing them."""
    pending = [(value, 0)]
    count = size = 0
    seen = set()
    while pending:
        item, depth = pending.pop()
        count += 1
        if depth > 32 or count > _NODE_LIMIT:
            _fail('Properties input exceeds the analysis limit.')
        if isinstance(item, (dict, list, tuple)):
            if len(item) + count > _NODE_LIMIT:
                _fail('Properties input exceeds the analysis limit.')
            if id(item) in seen:
                _fail('Properties input contains shared or recursive values.')
            seen.add(id(item))
            if isinstance(item, dict):
                if any(not isinstance(key, str) for key in item):
                    _fail('Properties input mapping keys must be strings.')
                pending.extend((key, depth + 1) for key in item)
                pending.extend((child, depth + 1) for child in item.values())
            else:
                pending.extend((child, depth + 1) for child in item)
        elif isinstance(item, str):
            size += len(item)
        elif item is not None and not isinstance(item, (bool, int, float)):
            _fail('Properties input must contain JSON values.')
        elif isinstance(item, float) and not math.isfinite(item):
            _fail('Properties input numbers must be finite.')
        if size > _FILE_LIMIT:
            _fail('Properties input exceeds the editor limit.')


def _test(value: object) -> tuple[str, dict]:
    if isinstance(value, str):
        name, options = value, {}
    elif isinstance(value, dict) and len(value) == 1:
        name, options = next(iter(value.items()))
        if options is None:
            options = {}
    else:
        _fail('Each generic test must be a name or a single-key mapping.')
    if not isinstance(name, str) or not _TEST_NAME.fullmatch(name) or not isinstance(options, dict):
        _fail('A generic test has an invalid name or options.')
    arguments = options.get('arguments', {})
    if not isinstance(arguments, dict):
        _fail('Generic test arguments must be a mapping.')
    if any(key in options for key in arguments):
        _fail('Generic test arguments are specified more than once.')
    normalized = {key: val for key, val in options.items() if key != 'arguments'} | arguments
    if 'config' in normalized and not isinstance(normalized['config'], dict):
        _fail('Generic test config must be a mapping.')
    if normalized.get('config') == {}:
        normalized.pop('config')
    builtin = name.removeprefix('dbt.')
    if builtin in {'unique', 'not_null', 'relationships', 'accepted_values'}:
        for key in ('column_name', 'name'):
            if key in normalized and (not isinstance(normalized[key], str) or not normalized[key].strip()):
                _fail(f'Generic test {key} must be a nonempty string.')
        if builtin == 'relationships' and any(not isinstance(normalized.get(key), str) or not normalized[key].strip()
                                               for key in ('to', 'field')):
            _fail('Relationships tests require explicit to and field arguments.')
        if builtin == 'accepted_values':
            values = normalized.get('values')
            if not isinstance(values, list) or not values or any(isinstance(v, (dict, list)) for v in values):
                _fail('Accepted-values tests require a nonempty list of literal values.')
            if 'quote' in normalized and not isinstance(normalized['quote'], bool):
                _fail('Accepted-values quote must be a boolean.')
    return name, normalized


def _test_key(value: object) -> tuple:
    def freeze(item):
        if isinstance(item, dict):
            return frozenset((freeze(key), freeze(val)) for key, val in item.items())
        if isinstance(item, (list, tuple)):
            return tuple(map(freeze, item))
        return type(item), item
    name, options = _test(value)
    return name.removeprefix('dbt.'), freeze(options)


def _same(left: Any, right: Any) -> bool:
    """Compare bounded YAML graphs without expanding unrelated alias DAGs."""
    pending = [(left, right)]
    seen = set()
    while pending:
        a, b = pending.pop()
        if type(a) is not type(b):
            return False
        pair = id(a), id(b)
        if pair in seen:
            continue
        seen.add(pair)
        if isinstance(a, dict):
            if a.keys() != b.keys():
                return False
            pending.extend((value, b[key]) for key, value in a.items())
        elif isinstance(a, list):
            if len(a) != len(b):
                return False
            pending.extend(zip(a, b))
        elif a != b and not (isinstance(a, float) and math.isnan(a) and math.isnan(b)):
            return False
    return True


def _tests(entry: dict) -> tuple[str | None, list]:
    keys = [key for key in ('tests', 'data_tests') if key in entry]
    if len(keys) > 1:
        _fail('Both tests and data_tests are defined on the same entry.')
    if not keys:
        return None, []
    key, = keys
    values = entry[key]
    if not isinstance(values, list) or len(values) > _LIMIT:
        _fail('Generic tests must be a bounded list.')
    for value in values:
        _test(value)
    return key, values


def _columns(columns: Sequence[dict]) -> list[dict]:
    if not isinstance(columns, (list, tuple)) or len(columns) > _LIMIT:
        _fail('Columns must be a list of at most 512 mappings.')
    _bounded(columns)
    names = set()
    result = []
    for column in columns:
        if not isinstance(column, dict) or set(column) - {'name', 'description', 'data_type', 'tests', 'data_tests'}:
            _fail('Columns accept only name, description, data_type and generic tests.')
        name = _name(column.get('name'), 'Column name')
        if name in names:
            _fail('Column names must be unique.')
        names.add(name)
        for key in ('description', 'data_type'):
            if key in column and not isinstance(column[key], str):
                _fail(f'Column {key} must be a string.')
        style, tests = _tests(column)
        entry = deepcopy(column)
        if style:
            unique = []
            identities = set()
            for test in tests:
                identity = _test_key(test)
                if identity not in identities:
                    identities.add(identity)
                    unique.append(deepcopy(test))
            entry[style] = unique
        result.append(entry)
    return result


class _Document:
    def __init__(self, text: str):
        if not isinstance(text, str) or len(text) > _FILE_LIMIT or len(text.encode('utf-8')) > _FILE_LIMIT:
            _fail('Properties YAML exceeds the editor limit.')
        self.newline = '\r\n' if '\r\n' in text else '\r' if '\r' in text else '\n'
        if _empty_document(text):
            text += (self.newline if text and not text.endswith(('\n', '\r')) else '') + 'version: 2' + self.newline
        # Event traversal bounds depth before PyYAML constructs Python objects.
        count = depth = 0
        active_anchors = []
        self.aliases: list[int] = []
        try:
            for event in yaml.parse(text, Loader=yaml.SafeLoader):
                count += 1
                if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                    depth += 1
                    active_anchors.append(event.anchor)
                elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                    depth -= 1
                    active_anchors.pop()
                elif isinstance(event, yaml.AliasEvent):
                    if event.anchor in active_anchors:
                        _fail('Recursive YAML aliases are not supported.')
                    self.aliases.append(event.start_mark.index)
                if count > _NODE_LIMIT or depth > 48:
                    _fail('Properties YAML exceeds the analysis limit.')
        except (yaml.YAMLError, RecursionError):
            _fail('Properties YAML is malformed.')
        self.text = text
        self.data, self.root = _yaml_document(text, 'workflow properties')
        if 'version' in self.data and (type(self.data['version']) is not int or self.data['version'] != 2):
            _fail('Properties YAML version must be 2.')
        self.expected = deepcopy(self.data)
        self.edits: list[tuple[int, int, str]] = []
        self.tokens = None
        self.appends: dict[int, tuple[yaml.MappingNode | yaml.SequenceNode, list | dict]] = {}
        self.removals: dict[int, tuple[yaml.SequenceNode, set[int]]] = {}
        self.shared = set()
        seen = set()
        pending = [self.root]
        while pending:
            node = pending.pop()
            if id(node) in seen:
                self.shared.add(id(node))
                continue
            seen.add(id(node))
            if isinstance(node, yaml.MappingNode):
                pending.extend(child for pair in node.value for child in pair)
            elif isinstance(node, yaml.SequenceNode):
                pending.extend(node.value)

    def safe(self, node: yaml.Node, *, subtree: bool = False) -> None:
        if subtree and any(node.start_mark.index <= pos < node.end_mark.index for pos in self.aliases):
            _fail('The selected properties contain YAML aliases.')
        pending = [node]
        while pending:
            item = pending.pop()
            if id(item) in self.shared:
                _fail('The selected properties contain YAML aliases or shared nodes.')
            if subtree:
                if isinstance(item, yaml.MappingNode):
                    if any(key.value == '<<' for key, _ in item.value):
                        _fail('The selected properties contain YAML merge aliases.')
                    pending.extend(child for pair in item.value for child in pair)
                elif isinstance(item, yaml.SequenceNode):
                    pending.extend(item.value)

    def append(self, node: yaml.Node | None, fragment: list | dict) -> None:
        if not fragment:
            return
        node = cast(yaml.MappingNode | yaml.SequenceNode, node)
        self.safe(node)
        if id(node) in self.appends:
            existing = self.appends[id(node)][1]
            existing.extend(fragment) if isinstance(existing, list) else existing.update(fragment)
        else:
            self.appends[id(node)] = (node, fragment.copy())

    def scalar(self, node: yaml.Node | None, value: str) -> None:
        node = cast(yaml.ScalarNode, node)
        self.safe(node)
        result = _replace_description(self.text, node, value)
        start, end = node.start_mark.index, node.end_mark.index
        size = len(result) - len(self.text)
        self.edits.append((start, end, result[start:end + size]))

    def remove(self, sequence: yaml.SequenceNode, indices: set[int]) -> None:
        if not indices:
            return
        self.safe(sequence)
        self.removals[id(sequence)] = (sequence, indices)

    def _remove(self, sequence: yaml.SequenceNode, indices: set[int], replacement: list | None) -> None:
        if self.tokens is None:
            self.tokens = tuple(yaml.scan(self.text, Loader=yaml.SafeLoader))
        if sequence.flow_style:
            # Keep comments/whitespace outside removed members; remove only the
            # commas that no longer separate two retained members.
            retained = [i for i in range(len(sequence.value)) if i not in indices]
            keep_commas = set(retained[:-1])
            for i, node in enumerate(sequence.value):
                if i in indices:
                    self.edits.append((node.start_mark.index, node.end_mark.index, ''))
                if i + 1 < len(sequence.value) and i not in keep_commas:
                    following = sequence.value[i + 1].start_mark.index
                    comma = next(t for t in self.tokens if isinstance(t, FlowEntryToken)
                                 and node.end_mark.index <= t.start_mark.index < following)
                    self.edits.append((comma.start_mark.index, comma.end_mark.index, ''))
            # A trailing comma is legal only when at least one member remains.
            if not retained:
                last = sequence.value[-1].end_mark.index
                for token in self.tokens:
                    if isinstance(token, FlowEntryToken) and last <= token.start_mark.index < sequence.end_mark.index:
                        self.edits.append((token.start_mark.index, token.end_mark.index, ''))
            return
        all_removed = len(indices) == len(sequence.value)
        for i in sorted(indices):
            node = sequence.value[i]
            lower = sequence.start_mark.index if i == 0 else sequence.value[i - 1].end_mark.index
            dash = next(t for t in self.tokens if isinstance(t, BlockEntryToken)
                        and lower <= t.start_mark.index <= node.start_mark.index
                        and t.start_mark.column == sequence.start_mark.column)
            start = dash.start_mark.index
            line_start = max(self.text.rfind('\n', 0, start), self.text.rfind('\r', 0, start)) + 1
            end = _content_end(node)
            # A block scalar may already include the final newline.
            if not self.text[:end].endswith(('\r', '\n')):
                match = re.search(r'\r\n|\r|\n', self.text[end:])
                end = end + match.end() if match else len(self.text)
            replacement_text = ''
            if all_removed and i == min(indices):
                rendered = yaml.safe_dump(replacement or [], sort_keys=False, allow_unicode=True, width=1000).rstrip('\n')
                replacement_text = (self.newline + ' ' * dash.start_mark.column).join(rendered.split('\n')) + self.newline
                if not replacement:
                    # An indentless block sequence may align with its mapping key;
                    # its empty flow replacement cannot occupy that same column.
                    replacement_text = '  ' + replacement_text
            else:
                start = line_start
            self.edits.append((start, end, replacement_text))

    def finish(self) -> str:
        for identity, (node, indices) in self.removals.items():
            replacement = None
            if len(indices) == len(node.value) and not node.flow_style and identity in self.appends:
                replacement = cast(list, self.appends.pop(identity)[1])
            self._remove(node, indices, replacement)
        for identity, (node, fragment) in self.appends.items():
            result = _append_yaml(self.text, node, fragment, self.newline)
            size = len(result) - len(self.text)
            end = node.end_mark.index
            if node.flow_style:
                pos = end - 1
            else:
                line_start = max(self.text.rfind('\n', 0, end), self.text.rfind('\r', 0, end)) + 1
                pos = end if self.text[line_start:end].strip() or end == len(self.text) and end != line_start else line_start
            insertion = result[pos:pos + size]
            removal = self.removals.get(identity)
            if node.flow_style and removal and len(removal[1]) == len(node.value):
                # All original members (and their commas) have been removed.
                insertion = insertion.removeprefix(',')
            self.edits.append((pos, pos, insertion))
        if not self.edits:
            return self.text
        pieces = []
        previous = 0
        for start, end, replacement in sorted(self.edits, key=lambda edit: (edit[0], edit[1])):
            if start < previous:
                _fail('Properties edits overlap.')
            pieces.extend((self.text[previous:start], replacement))
            previous = end
        pieces.append(self.text[previous:])
        result = ''.join(pieces)
        if len(result.encode('utf-8')) > _FILE_LIMIT:
            _fail('Merged properties exceed the editor limit.')
        if not _same(_yaml_document(result, 'workflow properties')[0], self.expected):
            _fail('The merge would change unrelated properties or shared YAML values.')
        return result


def _content_end(node: yaml.Node) -> int:
    if isinstance(node, yaml.MappingNode) and not node.flow_style:
        return max(_content_end(child) for pair in node.value for child in pair)
    if isinstance(node, yaml.SequenceNode) and not node.flow_style:
        return max(map(_content_end, node.value))
    return node.end_mark.index


def _entries(entry: dict, key: str) -> list[dict]:
    values = entry.get(key, [])
    if not isinstance(values, list) or len(values) > _LIMIT:
        _fail(f'{key} must be a bounded list of named mappings.')
    names = set()
    for value in values:
        if not isinstance(value, dict):
            _fail(f'{key} must contain named mappings.')
        name = _name(value.get('name'), f'{key} name')
        if name in names:
            _fail(f'{key} contains duplicate names.')
        names.add(name)
    return values


def _select(document: _Document, entry: dict, node: yaml.Node, key: str, name: str) -> tuple[dict, yaml.Node | None]:
    document.safe(node)
    values = _entries(entry, key)
    collection = _child(node, key)
    if collection is not None:
        document.safe(collection)
    for index, value in enumerate(values):
        if value['name'] == name:
            selected = cast(yaml.SequenceNode, collection).value[index]
            document.safe(selected)
            return value, selected
    return {'name': name}, None


def _add_entry(document: _Document, owner: yaml.Node, key: str, entry: dict) -> None:
    collection = _child(owner, key)
    document.append(collection, [entry]) if collection is not None else document.append(owner, {key: [entry]})


def _merge_columns(document: _Document, entry: dict, owner: yaml.Node, incoming: list[dict]) -> None:
    existing = _entries(entry, 'columns')
    nodes = cast(yaml.SequenceNode, _child(owner, 'columns'))
    by_name = {value['name']: (value, nodes.value[i]) for i, value in enumerate(existing)}
    additions = []
    for column in incoming:
        if column['name'] not in by_name:
            additions.append(column)
            continue
        value, node = by_name[column['name']]
        fields = {key: val for key, val in column.items() if key not in {'tests', 'data_tests'} and key not in value}
        old_style, old_tests = _tests(value)
        new_style, new_tests = _tests(column)
        identities = {_test_key(test) for test in old_tests}
        tests = []
        for test in new_tests:
            identity = _test_key(test)
            if identity not in identities:
                identities.add(identity)
                tests.append(test)
        if tests:
            style = old_style or new_style
            if old_style:
                document.append(_child(node, old_style), tests)
                value[old_style].extend(tests)
            else:
                fields[style] = tests
        document.append(node, fields)
        value.update(fields)
    if additions:
        if nodes is not None:
            document.append(nodes, additions)
            entry['columns'].extend(additions)
        else:
            document.append(owner, {'columns': additions})
            entry['columns'] = additions


def _self_reference(value: str, model: str) -> bool:
    match = re.fullmatch(r"\s*(?:\{\{\s*)?ref\(\s*(['\"])([^'\"]+)\1\s*\)\s*(?:\}\})?\s*", value)
    if not match or match[2] != model:
        return False
    return value.strip().startswith('{{') == value.strip().endswith('}}')


def _rewrite_tests(document: _Document, entry: dict, owner: yaml.Node, model: str,
                   renames: Mapping[str, str], drops: set[str]) -> None:
    style, tests = _tests(entry)
    if not style:
        return
    sequence = cast(yaml.SequenceNode, _child(owner, style))
    removed = set()
    for index, test in enumerate(tests):
        name, args = _test(test)
        if not isinstance(test, dict) or name.removeprefix('dbt.') not in {'unique', 'not_null', 'relationships', 'accepted_values'}:
            continue
        options = test[name]
        if not options:
            continue
        options_node = _child(sequence.value[index], name)
        fields = ['column_name'] if 'column_name' in args else []
        if name.removeprefix('dbt.') == 'relationships' and _self_reference(args['to'], model):
            fields.append('field')
        if any(args[field] in drops for field in fields):
            removed.add(index)
            continue
        for field in fields:
            if args[field] not in renames:
                continue
            target = options['arguments'] if field in options.get('arguments', {}) else options
            target_node = _child(options_node, 'arguments') if target is not options else options_node
            new = renames[args[field]]
            document.scalar(_child(target_node, field), new)
            target[field] = new
    document.remove(sequence, removed)
    entry[style] = [test for i, test in enumerate(tests) if i not in removed]


def merge_source_columns(text: str, source: str, table: str, columns: Sequence[dict]) -> str:
    """Add supplied source columns/tests without replacing authored properties."""
    _name(source, 'Source name')
    _name(table, 'Table name')
    incoming = _columns(columns)
    document = _Document(text)
    group, group_node = _select(document, document.expected, document.root, 'sources', source)
    if group_node is None:
        group['tables'] = [{'name': table, **({'columns': incoming} if incoming else {})}]
        _add_entry(document, document.root, 'sources', group)
        document.expected.setdefault('sources', []).append(group)
    else:
        entry, owner = _select(document, group, group_node, 'tables', table)
        if owner is None:
            if incoming:
                entry['columns'] = incoming
            _add_entry(document, group_node, 'tables', entry)
            group.setdefault('tables', []).append(entry)
        else:
            document.safe(owner, subtree=True)
            for column in _entries(entry, 'columns'):
                _tests(column)
            _merge_columns(document, entry, owner, incoming)
    return document.finish()


def merge_model_properties(text: str, model: str, columns: Sequence[dict], *,
                           renames: Mapping[str, str] | None = None, drops: Sequence[str] = ()) -> str:
    """Add properties/tests; only explicit column renames/drops alter existing data.

    Rename maps address columns, not models. Relationship targets are never guessed:
    only literal, unqualified self-ref fields inside this model are rewritten.
    """
    _name(model, 'Model name')
    incoming = _columns(columns)
    if renames is not None and not isinstance(renames, Mapping):
        _fail('Column renames must be a mapping.')
    renames = dict(renames or {})
    if not isinstance(drops, (list, tuple)) or len(drops) > _LIMIT or len(renames) > _LIMIT:
        _fail('Column renames and drops exceed the analysis limit.')
    for old, new in renames.items():
        _name(old, 'Old column name')
        _name(new, 'New column name')
        if old == new:
            _fail('A column rename must change its name.')
    for name in drops:
        _name(name, 'Dropped column name')
    if len(set(drops)) != len(drops) or len(set(renames.values())) != len(renames):
        _fail('Column rename/drop names must be unique.')
    dropped = set(drops)
    if (set(renames) & dropped or set(renames.values()) & (set(renames) | dropped)
            or {column['name'] for column in incoming} & (set(renames) | dropped)):
        _fail('Column renames, drops and additions conflict.')
    document = _Document(text)
    entry, owner = _select(document, document.expected, document.root, 'models', model)
    if owner is None:
        if renames or dropped:
            _fail('Cannot rename or drop columns on an undeclared model.')
        if incoming:
            entry['columns'] = incoming
        _add_entry(document, document.root, 'models', entry)
        document.expected.setdefault('models', []).append(entry)
        return document.finish()
    document.safe(owner, subtree=True)
    existing = _entries(entry, 'columns')
    for column in existing:
        _tests(column)
    _tests(entry)
    names = {column['name'] for column in existing}
    if any(old not in names or new in names for old, new in renames.items()) or dropped - names:
        _fail('Column rename/drop does not uniquely match existing properties.')
    nodes = cast(yaml.SequenceNode, _child(owner, 'columns'))
    removed = set()
    for index, column in enumerate(existing):
        name = column['name']
        if name in dropped:
            removed.add(index)
            continue
        column_node = nodes.value[index]
        if name in renames:
            document.scalar(_child(column_node, 'name'), renames[name])
            column['name'] = renames[name]
        _rewrite_tests(document, column, column_node, model, renames, dropped)
    _rewrite_tests(document, entry, owner, model, renames, dropped)
    # Merge while original node indices are still aligned with the expected list.
    _merge_columns(document, entry, owner, incoming)
    if removed:
        document.remove(nodes, removed)
        entry['columns'] = [column for i, column in enumerate(entry['columns']) if i not in removed]
    return document.finish()