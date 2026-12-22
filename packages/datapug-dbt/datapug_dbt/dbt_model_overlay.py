"""Incremental, immutable snapshots for edits to existing SQL model bodies."""
from copy import copy
from types import MappingProxyType

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_index import DbtIndex, _MAX_EDGES, _MAX_PROJECT_TEXT, _MAX_TEXT, _calls, _tags


def model_overlay(index: DbtIndex, previous: dict[str, str], drafts: dict[str, str]) -> DbtIndex | None:
    """None means discovery is needed; no partial update escapes on failure."""
    if previous == drafts:
        return index
    if previous.keys() - drafts.keys():
        # A removed draft needs a new disk baseline.
        return None
    changed = {p: text for p, text in drafts.items() if previous.get(p) != text}
    if any(
        'limit exceeded' in note.message
        or note.message == 'Additional dbt index warnings omitted.'
        or note.path in changed
        for note in index.warning_notes
    ):
        # Capacity limits may have omitted resources, and editing a file that already
        # has a discovery warning needs full discovery to clear or update that note.
        return None
    replacements = {}
    chars, calls = index._indexed_text_chars, index._indexed_calls
    for path, text in changed.items():
        owners = index.for_path(path)
        if (not path.lower().endswith('.sql') or not owners or len(text) > _MAX_TEXT
                or any(r.path != path or r.kind != 'model' for r in owners)):
            return None
        old = index.read(path)
        chars += len(text) - len(old)
        try:
            new_tags = tuple(_tags(text, strict=True))
            old_tags = tuple(_tags(old))
            # Model metadata belongs to discovery, not the dependency-only overlay.
            def configs(tags):
                return tuple(tuple(token.text for token in tag.tokens) for tag in tags
                             if any(token.text == 'config' for token in tag.tokens))
            if configs(new_tags) != configs(old_tags):
                return None
            new_calls = tuple(_calls(new_tags))
        except DbtError:
            return None  # Full discovery publishes the normal parser warning.
        calls += len(owners) * (len(new_calls) - sum(1 for _ in _calls(old_tags)))
        for resource in owners:
            targets, missing = {}, []
            for call in new_calls:
                target = None if call.dynamic else index.resolve(call.kind, call.args, call.kwargs,
                                                                  package=resource.package)
                if target is None:
                    missing.append(call)
                else:
                    targets[target.key] = None
            replacements[resource.key] = tuple(targets), tuple(missing)
    if chars > _MAX_PROJECT_TEXT or calls > _MAX_EDGES:
        return None
    up = dict(index.upstream)
    down = dict(index.downstream)
    unresolved = dict(index.unresolved)
    affected = set()
    for key, (targets, missing) in replacements.items():
        affected.update(set(up[key]) ^ set(targets))
        up[key] = targets
        if missing:
            unresolved[key] = missing
        else:
            unresolved.pop(key, None)
    if sum(map(len, up.values())) > _MAX_EDGES:
        return None
    # Match discovery order, including multi-version models and artifact nodes.
    if affected:
        reverse = {target: [] for target in affected}
        for owner, targets in up.items():
            for target in targets:
                if target in reverse:
                    reverse[target].append(owner)
        down.update((target, tuple(owners)) for target, owners in reverse.items())
    result = copy(index)
    result._texts = MappingProxyType({**index._texts, **changed})
    result._indexed_text_chars, result._indexed_calls = chars, calls
    result.upstream, result.downstream = MappingProxyType(up), MappingProxyType(down)
    result.unresolved = MappingProxyType(unresolved)
    return result
