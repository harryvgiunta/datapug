"""Map only unchanged SQL in a corresponding, revision-checked dbt compile result."""
from __future__ import annotations

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_index import _MAX_TEXT, _calls, _tags
from datapug.sql import relation_parts


def counterpart(source: str, compiled: str, offset: int, *, from_compiled: bool = False) -> int | None:
    """Intersect earliest and latest possible locations of each literal SQL segment.

    With only standalone literal relation substitutions and no whitespace control,
    dbt preserves every segment, in order. If its earliest/latest positions differ,
    even a verbatim occurrence is not sufficient evidence to navigate to it.
    """
    if max(len(source), len(compiled)) > _MAX_TEXT or not 0 <= offset <= len(compiled if from_compiled else source):
        return None
    try:
        tags = tuple(_tags(source, strict=True))
    except DbtError:
        return None
    if not tags:
        return offset if source == compiled else None
    pieces = []
    start = 0
    for tag in tags:
        if (tag.kind != '{' or source[tag.start + 2] in '-+' or source[tag.end - 3] in '-+'
                or not any(call.standalone and not call.dynamic for call in _calls((tag,)))):
            return None
        pieces.append((start, source[start:tag.start]))
        start = tag.end
    pieces.append((start, source[start:]))
    prefix, suffix = pieces[0][1], pieces[-1][1]
    if not compiled.startswith(prefix) or not compiled.endswith(suffix):
        return None
    left, right = len(prefix), len(compiled) - len(suffix)
    if left > right:
        return None
    earliest = [0]
    for _, literal in pieces[1:-1]:
        pos = compiled.find(literal, left, right)
        if pos < 0:
            return None
        earliest.append(pos)
        left = pos + len(literal)
    earliest.append(right)
    for i in range(len(pieces) - 2, 0, -1):
        right = compiled.rfind(pieces[i][1], len(prefix), right)
        if right != earliest[i]:
            return None
    result = None
    for i, ((source_start, literal), position) in enumerate(zip(pieces, earliest)):
        if i:
            gap = compiled[earliest[i - 1] + len(pieces[i - 1][1]):position]
            if len(gap) > 2048 or not relation_parts(gap) or '--' in gap or '/*' in gap:
                return None
        before, after = (position, source_start) if from_compiled else (source_start, position)
        if literal and (before <= offset < before + len(literal)
                        or i == len(pieces) - 1 and offset == before + len(literal)):
            result = after + offset - before
    return result
