"""Project one reviewed dbt resource onto a baseline, independently of diff hunks."""

from dataclasses import dataclass

from functools import lru_cache

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_index import _resource_name
from datapug_dbt.yaml_form import YamlFormDocument, YamlFormError, YamlPath

type EntryKey = tuple[str, str, str]  # DbtResource.kind, source, name
type _Path = tuple[str, ...]  # uses names instead of unstable sequence indices

_KINDS = {
    'models': 'model', 'seeds': 'seed', 'snapshots': 'snapshot', 'analyses': 'analysis',
    'tests': 'test', 'data_tests': 'test', 'unit_tests': 'unit_test', 'exposures': 'exposure',
    'sources': 'source',
}
_UNSAFE = 'Cannot safely isolate this YAML entry. Review the file instead.'


@dataclass(frozen=True, slots=True)
class _Row:
    path: YamlPath
    gap: int  # start of any blank lines/comments before this sibling
    start: int  # first line of the key or dash
    end: int  # through the last concrete token's line, including inline comments


class _Index:
    def __init__(self, text: str):
        try:
            self.doc = YamlFormDocument(text)
        except YamlFormError:
            raise DbtError(_UNSAFE) from None
        self.text = self.doc._source  # normalized offsets, restore EOLs at publication
        self.scopes: dict[_Path, dict[str, _Row]] = {}
        self.entries: dict[EntryKey, _Path] = {}
        for section, root in self._rows((), (), named=False).items():
            if section == 'version' and self.doc.kind(root.path) not in ('integer', 'text'):
                raise DbtError(_UNSAFE)
            if section not in _KINDS:
                continue
            rows = self._rows((section,), root.path)
            if section != 'sources':
                self._resources((section,), rows)
                continue
            for group, source in rows.items():
                fields = self._rows((section, group), source.path, named=False)
                if 'tables' in fields:
                    parent = (section, group, 'tables')
                    self._resources(parent, self._rows(parent, fields['tables'].path), group)

    def _line_end(self, pos: int) -> int:
        if pos and self.text[pos - 1] == '\n':  # literal or folded scalar
            return pos
        newline = self.text.find('\n', pos)
        return len(self.text) if newline < 0 else newline + 1

    def _name(self, path: YamlPath) -> str:
        node = self.doc._nodes.get(path + ('name',))
        if not node or node.kind != 'text' or not _resource_name(node.value) or not node.value.strip():
            raise DbtError(_UNSAFE)
        return node.value

    def _rows(self, scope: _Path, path: YamlPath, *, named: bool = True) -> dict[str, _Row]:
        parent = self.doc._node(path)
        if parent.kind != ('list' if named else 'mapping'):
            raise DbtError(_UNSAFE)
        # Only an inline empty list can be expanded without disturbing flow
        # punctuation or losing comments inside a collection.
        if not parent.block and (not named or self.text[parent.start:parent.end] != '[]'
                                 or '\n' in self.text[parent.key_end:parent.start]):
            raise DbtError(_UNSAFE)
        rows: dict[str, _Row] = {}
        self.scopes[scope] = rows
        gap = self._line_end(parent.key_end) if named else None
        for child in parent.children:
            node = self.doc._node(child)
            name = self._name(child) if named else str(child[-1])
            start = self.text.rfind('\n', 0, node.entry) + 1
            if name in rows or (gap is not None and start < gap):
                raise DbtError(_UNSAFE)
            end = self._line_end(node.end)
            rows[name] = _Row(child, start if gap is None else gap, start, end)
            gap = end
        return rows

    def _resources(self, parent: _Path, rows: dict[str, _Row], source: str = '') -> None:
        for name, row in rows.items():
            key = _KINDS[parent[0]], source, name
            if key in self.entries:
                raise DbtError(_UNSAFE)
            columns = self.doc._nodes.get(row.path + ('columns',))
            if columns and (columns.kind != 'list' or
                            len({self._name(p) for p in columns.children}) != len(columns.children)):
                raise DbtError(_UNSAFE)
            self.entries[key] = parent + (name,)

    def row(self, path: _Path) -> _Row:
        return self.scopes[path[:-1]][path[-1]]

    def body(self, path: _Path) -> str:
        row = self.row(path)
        return self.text[row.start:row.end].removesuffix('\n')

    def project(self, path: _Path, depth: int) -> str:
        """Take just the missing branch. Keep a new source's fields on either side of tables."""
        if depth == 0:
            start, end = 0, len(self.text)
        else:
            row = self.row(path[:depth])
            start, end = row.gap, row.end
        parts = []
        for level in range(depth, len(path)):
            if level == 2:  # fields of a new source, not sibling resources
                continue
            for name, other in self.scopes[path[:level]].items():
                if name == path[level] or (level == 0 and name == 'version'):
                    continue
                parts.append((other.gap, other.end))
        chunks = []
        for left, right in sorted(parts):
            chunks.append(self.text[start:left])
            start = right
        chunks.append(self.text[start:end])
        return ''.join(chunks)


def _changes(old: _Index, new: _Index) -> set[EntryKey]:
    # Named rows must retain their relative order and indentation. In particular
    # an apparent insertion cannot double as a move or a list-style conversion.
    for scope in old.scopes.keys() & new.scopes.keys():
        a, b = old.scopes[scope], new.scopes[scope]
        if [k for k in a if k in b] != [k for k in b if k in a]:
            raise DbtError(_UNSAFE)
        if a and b:
            path_a = old.row(scope).path if scope else ()
            path_b = new.row(scope).path if scope else ()
            if old.doc._node(path_a).column != new.doc._node(path_b).column:
                raise DbtError(_UNSAFE)
    changed = set()
    for key, path in new.entries.items():
        if key in old.entries:
            if old.entries[key] != path:
                raise DbtError(_UNSAFE)
            if old.body(path) == new.body(path):
                continue
        # Never insert a missing tables key before the source mapping's dash.
        elif (len(path) == 4 and path[:2] in old.scopes and path[:3] not in old.scopes
              and next(k for k in new.scopes[path[:2]] if k == 'tables' or k in old.scopes[path[:2]]) == 'tables'):
            continue
        changed.add(key)
    for key, path in old.entries.items():
        # Never remove a parent implicitly or leave a null collection.
        if (key not in new.entries and path[:-1] in new.scopes
                and (len(old.scopes[path[:-1]]) > 1 or not new.scopes[path[:-1]])):
            changed.add(key)
    return changed


@lru_cache(maxsize=128)
def changed_entries(before: str, after: str) -> frozenset[EntryKey]:
    """Find selectable changes in two bounded parses, not one parse per resource."""
    if before == after:
        return frozenset()
    try:
        return frozenset(_changes(_Index(before), _Index(after)))
    except DbtError:
        return frozenset()


def _insert(old: _Index, new: _Index, path: _Path) -> tuple[int, int, str]:
    # Find the first missing ancestor and insert before the next common sibling.
    # Recomputing that anchor on each acceptance makes the order immaterial.
    depth = next(i for i, part in enumerate(path) if part not in old.scopes[path[:i]])
    scope, name = path[:depth], path[depth]
    siblings = old.scopes[scope]
    if not siblings:
        if not scope:  # new file: keep version and document framing only
            chunk = new.project(path, 0)
            if old.text:  # keep an existing comment-only file's own preamble
                chunk = chunk[next(iter(new.scopes[()].values())).start:]
            return len(old.text), len(old.text), chunk
        # An explicit [] placeholder: retain the old key and its comment.
        parent = old.row(scope)
        node = old.doc._node(parent.path)
        header = old.text[parent.start:node.start].rstrip(' ') + old.text[node.end:parent.end]
        return parent.start, parent.end, header.removesuffix('\n') + '\n' + new.project(path, depth + 1)
    chunk = new.project(path, depth + 1)
    names = iter(new.scopes[scope])
    for other in names:
        if other == name:
            break
    anchor = next((other for other in names if other in siblings), None)
    if anchor is None:
        pos = next(reversed(siblings.values())).end
    else:
        row, target = siblings[anchor], new.scopes[scope][anchor]
        pos = row.gap
        # A previous header may now precede the inserted run rather than
        # the surviving sibling. Do not copy that header a second time.
        if row.gap < row.start and target.gap == target.start:
            pos = row.start
            chunk = chunk.removeprefix(old.text[row.gap:row.start])
        elif not scope and row == next(iter(siblings.values())):
            remaining = new.text[target.gap:target.start]
            gap = pos - len(remaining)
            if gap >= 0 and (gap == 0 or old.text[gap - 1] == '\n') and old.text[gap:pos] == remaining:
                pos = gap
    return pos, pos, chunk


def apply_entry(before: str, after: str, entry: EntryKey) -> str:
    """Splice only this entry, or refuse rather than substituting the full file."""
    old, new = _Index(before), _Index(after)
    if entry not in _changes(old, new):
        raise DbtError(_UNSAFE)
    if entry not in old.entries:
        start, end, chunk = _insert(old, new, new.entries[entry])
    else:
        path = old.entries[entry]
        row = old.row(path)
        start, end = row.start, row.end
        if entry in new.entries:
            chunk = new.body(path) + '\n'
        elif len(old.scopes[path[:-1]]) == 1:
            parent = old.row(path[:-1])
            colon = old.text.index(':', old.doc._node(parent.path).key_end) + 1
            start = colon
            keep = row.start if old.text[row.gap:row.start].strip() else row.gap
            chunk = ' []' + old.text[colon:keep]
        else:
            chunk = ''
            if not old.text[row.gap:start].strip():
                start = row.gap
    prefix, suffix = old.text[:start], old.text[end:]
    if chunk and prefix and not prefix.endswith('\n') and start == end:
        prefix += '\n'
    result = prefix + chunk + suffix
    if not suffix and result:
        if (old.text or new.text).endswith('\n'):
            if not result.endswith('\n'):
                result += '\n'
        else:
            result = result.removesuffix('\n')
    # Shadow Git and the editor may disagree about EOLs. Keep the baseline's
    # convention until every other character matches the reviewed target.
    eol = new.doc._eol if result == new.text or '\n' not in old.text else old.doc._eol
    result = result.replace('\n', eol)
    check = _Index(result)
    expected = old.entries.copy()
    if entry in new.entries:
        expected[entry] = new.entries[entry]
    else:
        del expected[entry]
    if check.entries != expected:
        raise DbtError(_UNSAFE)
    # Check all leaves, including existing shared fields. A neighboring |+
    # scalar, for example, can swallow whitespace at an insertion point.
    selected = new.entries.get(entry)
    for scope, rows in check.scopes.items():
        for name, row in rows.items():
            leaf = scope + (name,)
            if leaf in check.scopes:
                continue
            origin = new if leaf == selected or name not in old.scopes.get(scope, {}) else old
            original = origin.scopes.get(scope, {}).get(name)
            if not original or check.doc._model(row.path) != origin.doc._model(original.path):
                raise DbtError(_UNSAFE)
    return result
