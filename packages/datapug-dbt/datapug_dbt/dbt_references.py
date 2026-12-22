"""Caret-based references against one immutable dbt index snapshot."""
from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_analysis import DbtAnalysis, analyze_file
from datapug_dbt.dbt_files import file_revision
from datapug_dbt.dbt_index import DbtIndex, DbtResource, _IDENTIFIER, _calls, _static_call, _tags, template_calls
from datapug.sql import SchemaContext

_LIMIT = 300
_COLUMN_FILES = 64
_NEWLINE = re.compile(r'\r\n?|\n')


@dataclass(frozen=True)
class DbtReference:
    path: str
    row: int
    column: int
    revision: str
    detail: str = ''


@dataclass(frozen=True)
class DbtReferences:
    label: str
    locations: tuple[DbtReference, ...]
    limited: bool


def _at(span: tuple[int, int], offset: int) -> bool:
    return span[0] <= offset < span[1] or offset == span[1] and span[1] > span[0]


def _symbol_sites(index: DbtIndex, path: str, text: str):
    """Yield exact local call/declaration spans. Unknown or shadowed names stay unbound."""
    yaml = path.lower().endswith(('.yaml', '.yml'))
    markdown = path.lower().endswith('.md')
    regions = index.description_ranges.get(path, ()) if yaml else ((0, len(text)),)
    for base, end in regions:
        tags = tuple(_tags(text[base:end]))
        shadowed = set()
        for tag in tags:
            if tag.kind != '%' or not tag.tokens:
                continue
            words = [token.text for token in tag.tokens]
            if tag.broken or not tag.closed:
                continue
            if words[0] in {'set', 'for', 'with', 'import', 'from', 'call'}:
                stop = next((i for i, word in enumerate(words) if word in {'=', 'in'}), len(words))
                shadowed.update(words[1:stop])
            elif words[0] in {'macro', 'test'}:
                shadowed.update(words[3:])  # Conservative across scopes, including declaration defaults.
                if words[0] == 'macro' and len(words) >= 2:
                    definition = index.symbols.get(('macro', words[1]))
                    if definition is None or definition.path != path:
                        shadowed.add(words[1])
        for tag in tags:
            t = tag.tokens
            if not t or tag.broken or not tag.closed:
                continue
            declaration = tag.kind == '%' and t[0].text in {'macro', 'docs', 'test', 'materialization', 'snapshot'}
            if declaration and len(t) > 1 and (kind := {'docs': 'doc', 'macro': 'macro'}.get(t[0].text)):
                target = index.symbols.get((kind, t[1].text))
                yield base + t[1].start, base + t[1].end, target if target and target.path == path else None, True
            if markdown:
                continue
            for i, token in enumerate(t[:-1]):
                if (not _IDENTIFIER.fullmatch(token.text) or t[i + 1].text != '(' or declaration and i == 1
                        or i and t[i - 1].text in {'|', 'is'}
                        or i >= 2 and t[i - 2].text == 'is' and t[i - 1].text == 'not'):
                    continue
                lo, hi, target = token.start, token.end, None
                if token.text == 'doc' and not (i and t[i - 1].text == '.'):
                    close = next((j for j in range(i + 2, min(i + 7, len(t))) if t[j].text == ')'), None)
                    if close is not None:
                        hi = t[close].end
                        literal = _static_call('doc', t[i + 2:close])
                        if literal and 'doc' not in shadowed:
                            args = literal[0]
                            if len(args) == 1 or args[0] == index.package:
                                target = index.symbols.get(('doc', args[-1]))
                elif not yaml and token.text not in {'ref', 'source'}:
                    qualified = bool(i and t[i - 1].text == '.')
                    if qualified:
                        if (i < 2 or t[i - 2].text != index.package or i > 2 and t[i - 3].text in {'.', '|', 'is'}
                                or index.package in shadowed):
                            continue
                        lo = t[i - 2].start
                    if qualified or token.text not in shadowed:
                        target = index.symbols.get(('macro', token.text))
                else:
                    continue
                yield base + lo, base + hi, target, False


def local_symbol_at(index: DbtIndex, path: str, text: str, offset: int) -> DbtResource | None:
    if path.lower().endswith(('.yml', '.yaml')) and index.read(path) != text:
        raise DbtError('Wait for this YAML draft to be indexed.')
    for lo, hi, target, _ in _symbol_sites(index, path, text):
        if _at((lo, hi), offset):
            if target is None:
                raise DbtError('No unambiguous local definition for this Jinja symbol.')
            return target
    return None


def _symbol(index: DbtIndex, path: str, text: str, offset: int,
            analysis: DbtAnalysis) -> tuple[DbtResource, str | None]:
    owners = index.for_path(path)
    authored = tuple(resource for resource in owners if resource.path == path)
    if target := local_symbol_at(index, path, text, offset):
        return target, None
    if path.lower().endswith('.sql'):
        tag = next((tag for tag in _tags(text, strict=True) if _at((tag.start, tag.end), offset)), None)
        calls = [call for call in _calls((tag,)) if _at((call.start, call.end), offset) or call.standalone] if tag else []
        if len(calls) == 1:
            call = calls[0]
            target = None if call.dynamic else index.resolve(call.kind, call.args, call.kwargs)
            if target is not None:
                return target, None
            raise DbtError(f'This {call.kind}() is not statically resolved.')
        if tag is not None:
            raise DbtError('No unambiguous static reference at this Jinja location.')
        output = analysis.output_at(offset)
        if output is not None and len(authored) == 1 and authored[0].kind in {'model', 'snapshot'}:
            return authored[0], output.column.name
        uses = {(use.source.key, use.source.column) for use in analysis.uses
                if not use.implicit and _at((use.start, use.end), offset)}
        if len(uses) == 1:
            key, column = next(iter(uses))
            return index.resources[key], column
        # A file-level lookup is intentional on the leading SELECT/WITH, not on an unbound identifier.
        head = re.match(r'\s*(?:select|with)\b', text, re.IGNORECASE)
        if len(authored) == 1 and head and offset <= head.end() and authored[0].kind in {'model', 'test', 'analysis'}:
            return authored[0], None
    elif path.lower().endswith(('.yml', '.yaml')):
        row = sum(1 for _ in _NEWLINE.finditer(text, 0, offset))
        line_start = max(text.rfind('\n', 0, offset), text.rfind('\r', 0, offset)) + 1
        name = re.match(r'''\s*(?:-\s*)?name:\s*(['"]?)([\w.-]+)\1(?=\s*(?:[#\r\n]|$))''', text[line_start:])
        if name and name.start(2) <= offset - line_start <= name.end(2):
            matches = [r for r in owners if r.name == name[2] and (r.path == path and r.row == row or
                       r.properties_path == path and r.properties_row == row)]
            if len(matches) == 1:
                return matches[0], None
    raise DbtError('Put the caret on an indexed dbt symbol, resolved column, or the leading SELECT/WITH of a model.')


def find_references(index: DbtIndex, path: str, text: str, offset: int,
                    analysis: DbtAnalysis, schema: SchemaContext) -> DbtReferences:
    resource, column = _symbol(index, path, text, offset, analysis)
    found: dict[tuple[str, int, int], DbtReference] = {}
    revisions = {}
    limited = bool(index.warnings)

    def add(file, authored, start, detail=''):
        nonlocal limited
        if len(found) >= _LIMIT:
            limited = True
            return
        row = base = 0
        for match in _NEWLINE.finditer(authored, 0, start):
            row += 1
            base = match.end()
        where = (file, row, start - base)
        if where not in found:
            if file not in revisions:
                revisions[file] = file_revision(authored)
            found[where] = DbtReference(*where, revisions[file], detail)

    if resource.kind in {'doc', 'macro'}:
        def documents():
            yield from index.sql_files()
            for file in index.description_ranges:
                yield file, index.read(file)
        for file, authored in documents():
            for lo, _, target, declaration in _symbol_sites(index, file, authored):
                if target == resource and not declaration:
                    add(file, authored, lo)
            if len(found) >= _LIMIT:
                break
        limited = True  # Literal local calls only; dynamic dispatch is not statically enumerable.
    elif column is None:
        matched = set()
        for file, authored in index.sql_files():
            for call in template_calls(authored):
                if call.dynamic:
                    limited = True
                elif index.resolve(call.kind, call.args, call.kwargs) == resource:
                    add(file, authored, call.name_span[0] if call.name_span else call.start)
                    matched.add(file)
            if len(found) >= _LIMIT:
                limited = True
                break
        for consumer in index.dependencies(resource.key, direction='downstream'):
            if not consumer.path:
                limited = True
            elif consumer.path not in matched:
                try:
                    authored = index.read(consumer.path)
                except DbtError:
                    limited = True
                else:
                    start = next((match.end() for row, match in enumerate(_NEWLINE.finditer(authored), 1)
                                  if row == consumer.row), 0)
                    add(consumer.path, authored, start, 'Resource dependency')
    else:
        if index.unresolved:
            limited = True
        pending = deque([(resource.key, column)])
        visited = set(pending)
        parsed = {}
        while pending and len(found) < _LIMIT:
            key, name = pending.popleft()
            for consumer in index.dependencies(key, direction='downstream'):
                file = consumer.path
                if file not in parsed:
                    if not file.lower().endswith('.sql') or len(parsed) >= _COLUMN_FILES:
                        limited = True
                        continue
                    try:
                        authored = index.read(file)
                    except DbtError:
                        limited = True
                        continue
                    result = analyze_file(index, file, authored, index.dialect, schema)
                    parsed[file] = authored, result
                    limited |= not result.complete
                authored, result = parsed[file]
                for use in result.uses:
                    if (use.source.key, use.source.column) == (key, name):
                        add(file, authored, use.start, 'Implicit SELECT * use' if use.implicit else '')
                if consumer.kind in {'model', 'snapshot'}:
                    for field in result.columns:
                        source = field.name_from
                        pair = consumer.key, field.column.name
                        if source is not None and (source.key, source.column) == (key, name) and pair not in visited:
                            visited.add(pair)
                            pending.append(pair)
        limited |= bool(pending)
    label = resource.label if column is None else f'{resource.label} · {column}'
    return DbtReferences(label, tuple(found[key] for key in sorted(found)), limited)
