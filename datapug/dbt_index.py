"""Bounded offline dbt discovery and literal Jinja spans. No templates are evaluated."""
from __future__ import annotations

import ast
import csv
import io
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import MappingProxyType
from typing import TypeGuard

import yaml

from datapug.dbt import (DbtError, _artifact_directory, _literal, _load_manifest, _UniqueLoader,
                        _refine_yaml_error, _variable_owner, _yaml, yaml_error_hint)
from datapug.dbt_files import DbtFiles, file_revision
from datapug.dbt_ignore import DbtIgnore
from datapug.dbt_profiles import DbtTarget, DbtTargetSettings
from datapug.sql import ColumnDef, quote_identifier, relation_parts

_MAX_TEXT = 2 * 1024 * 1024
_MAX_TAGS = 8_192
_MAX_TOKENS = 40_000
_MAX_DEPTH = 128
_OPEN = re.compile(r"\{[{%#]")
_RAW_END = re.compile(r"\{%[-+]?\s*endraw\s*[-+]?%\}")
# Match strings before punctuation so a balanced string can contain a Jinja delimiter.
_TOKEN = re.compile(r'''\s+|'[^'\\]*(?:\\[\s\S][^'\\]*)*'|"[^"\\]*(?:\\[\s\S][^"\\]*)*"|[A-Za-z_]\w*|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|[^\s]''')
_IDENTIFIER = re.compile(r"[A-Za-z_]\w*\Z")
_OPEN_TO_CLOSE = {"(": ")", "[": "]", "{": "}"}
_CLOSERS = frozenset(_OPEN_TO_CLOSE.values())
_DECLARATIONS = {"macro", "snapshot", "test", "materialization", "docs"}


@dataclass(frozen=True, slots=True)
class _Token:
    text: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class _Tag:
    kind: str
    start: int
    end: int
    body_start: int
    body_end: int
    tokens: tuple[_Token, ...] = ()
    closed: bool = True
    broken: bool = False


def _tags(text: str, *, strict: bool = False) -> Iterator[_Tag]:
    """Leave application SQL opaque; Jinja processes it even inside SQL comments."""
    def fail(message: str) -> None:
        if strict:
            raise DbtError(message)

    if len(text) > _MAX_TEXT:
        fail("Jinja document exceeds the offline analysis limit.")
        return
    pos = total = tags = 0
    while match := _OPEN.search(text, pos):
        tags += 1
        if tags > _MAX_TAGS:
            fail("Jinja tag limit exceeded.")
            return
        start = match.start()
        kind = match[0][1]
        pos = match.end()
        if text[pos:pos + 1] in {"-", "+"}:
            pos += 1
        body_start = pos
        if kind == "#":
            close = text.find("#}", pos)
            end = len(text) if close < 0 else close + 2
            if close < 0:
                fail("Unclosed Jinja comment.")
            yield _Tag(kind, start, end, body_start, end, closed=close >= 0)
            pos = end
            continue
        delimiter = "}}" if kind == "{" else "%}"
        stack, tokens = [], []
        broken = closed = False
        body_end = end = len(text)
        while pos < len(text):
            control = int(text[pos] in "-+")
            if (kind == "%" or not stack or stack[-1] != "}") and text.startswith(delimiter, pos + control):
                body_end, end = pos, pos + len(delimiter) + control
                closed = True
                break
            if _OPEN.match(text, pos):
                # Recover past an incomplete tag without losing later draft edits.
                body_end = end = pos
                broken = True
                break
            token = _TOKEN.match(text, pos)
            assert token is not None
            word = token[0]
            if word in {"'", '"'}:
                # Incomplete quote (while editing): preserve its exact prefix, and keep
                # any existing tag delimiter out of that token for completion edits.
                close = text.find(delimiter, token.end())
                body_end = len(text) if close < 0 else close - int(text[close - 1] in "-+")
                end = len(text) if close < 0 else close + 2
                tokens.append(_Token(text[pos:body_end], pos, body_end))
                broken, closed = True, close >= 0
                break
            if not word.isspace():
                total += 1
                if total > _MAX_TOKENS or len(stack) >= _MAX_DEPTH:
                    fail("Jinja token or nesting limit exceeded.")
                    return
                if word in _OPEN_TO_CLOSE:
                    stack.append(_OPEN_TO_CLOSE[word])
                elif word in _CLOSERS:
                    if not stack or stack[-1] != word:
                        broken = True
                    else:
                        stack.pop()
                tokens.append(_Token(word, pos, token.end()))
            pos = token.end()
        broken |= bool(stack)
        if not closed or broken:
            fail(f"Unclosed or unbalanced Jinja tag at character {start + 1}.")
        if kind == "%" and len(tokens) == 1 and tokens[0].text == "raw" and closed and not broken:
            raw_end = _RAW_END.search(text, end)
            if raw_end is None:
                fail("Unclosed Jinja raw block.")
            raw_limit = raw_end.end() if raw_end else len(text)
            yield _Tag("raw", start, raw_limit, end, raw_end.start() if raw_end else raw_limit,
                       closed=raw_end is not None)
            pos = raw_limit
        else:
            if strict and tokens and tokens[0].text in {"raw", "endraw"} and kind == "%":
                fail("Malformed Jinja raw block.")
            yield _Tag(kind, start, end, body_start, body_end, tuple(tokens), closed, broken)
            pos = end


def _string(token: _Token) -> str | None:
    word = token.text
    if len(word) < 2 or word[0] not in {"'", '"'} or word[-1] != word[0]:
        return None
    if "\\" not in word:
        return word[1:-1]
    try:
        # Use a string literal decoder only, never a Jinja or Python evaluator.
        # Triple quotes allow physical newlines as in Jinja's string tokens.
        value = ast.literal_eval(word[0] * 2 + word + word[0] * 2)
        return value if isinstance(value, str) else None
    except (SyntaxError, ValueError, RecursionError):
        return None


def _version(value: object) -> str:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text = str(value)
        if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,127}", text):
            return text
    return ""


def _version_literal(tokens: tuple[_Token, ...]) -> str | int | float | None:
    if len(tokens) != 1:
        return None
    node = tokens[0]
    value = _string(node)
    if value is not None:
        return value if _version(value) else None
    if not re.fullmatch(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", node.text) or len(node.text) > 128:
        return None
    value = float(node.text) if any(mark in node.text for mark in ".eE") else int(node.text)
    return value if _version(value) else None


@dataclass(frozen=True, slots=True)
class DbtCall:
    kind: str
    start: int
    end: int
    args: tuple[str, ...]
    kwargs: dict[str, str | int | float]
    dynamic: bool
    name_span: tuple[int, int] | None
    tag_start: int
    tag_end: int
    standalone: bool


def _static_call(kind: str, tokens: tuple[_Token, ...]) -> tuple[tuple[str, ...], dict, tuple[int, int] | None] | None:
    if not 1 <= len(tokens) <= 9:
        return None
    args, kwargs, spans = [], {}, []
    cursor = 0
    while cursor < len(tokens):
        token = tokens[cursor]
        if cursor + 1 < len(tokens) and tokens[cursor + 1].text == "=":
            if kind != "ref" or kwargs or token.text not in {"v", "version"}:
                return None
            value = _version_literal(tokens[cursor + 2:cursor + 3])
            if value is None:
                return None
            kwargs[token.text] = value
            cursor += 3
        else:
            value = _string(token)
            if kwargs or not _resource_name(value) or len(args) >= 2:
                return None
            args.append(value)
            spans.append((token.start, token.end))
            cursor += 1
        if cursor < len(tokens):
            if tokens[cursor].text != ",":
                return None
            cursor += 1
    if not args or kind == "source" and len(args) != 2:
        return None
    return tuple(args), kwargs, spans[-1]


def _calls(tags: Iterable[_Tag], *, strict: bool = False) -> Iterator[DbtCall]:
    for tag in tags:
        tokens = tag.tokens
        pairs, stack = {}, []
        for i, token in enumerate(tokens):
            if token.text in _OPEN_TO_CLOSE:
                stack.append(i)
            elif token.text in _CLOSERS and stack and _OPEN_TO_CLOSE[tokens[stack[-1]].text] == token.text:
                pairs[stack.pop()] = i
        if strict:
            for i, token in enumerate(tokens):
                if token.text.startswith(("'", '"')) and ("{" in token.text or "\\" in token.text):
                    decoded = _string(token)
                    if decoded and _OPEN.search(decoded) and re.search(r"\b(?:ref|source)\b", decoded):
                        raise DbtError(f"Embedded Jinja dependency at character {token.start + 1} is not editable safely.")
                if (token.text == "[" and i and tokens[i - 1].text in {"builtins", "context"}
                        and i + 1 < len(tokens) and _string(tokens[i + 1]) in {"ref", "source"}):
                    raise DbtError(f"Indirect dbt function lookup at character {token.start + 1} is not editable safely.")
        for i, token in enumerate(tokens):
            kind = token.text
            if kind not in {"ref", "source"}:
                continue
            start = i
            if i and tokens[i - 1].text == ".":
                if i < 2 or tokens[i - 2].text != "builtins" or i >= 3 and tokens[i - 3].text == ".":
                    continue
                start = i - 2
            if i + 1 == len(tokens) or tokens[i + 1].text != "(":
                if strict:
                    raise DbtError(f"Indirect use of {kind} at character {token.start + 1} is not editable safely.")
                continue
            if tag.kind == "%" and i == 1 and tokens[0].text in _DECLARATIONS:
                if strict:
                    raise DbtError(f"A local declaration shadows {kind} at character {token.start + 1}.")
                continue  # A declaration, not an invocation.
            close = pairs.get(i + 1)
            if close is None and strict:
                raise DbtError(f"Unclosed {kind}() at character {token.start + 1}.")
            static = (_static_call(kind, tokens[i + 2:close])
                      if close is not None and close - i <= 11 else None)
            args, kwargs, name_span = static if static is not None else ((), {}, None)
            yield DbtCall(kind, tokens[start].start, tokens[close].end if close is not None else tag.body_end,
                          args, kwargs, static is None, name_span, tag.start, tag.end,
                          tag.kind == "{" and tag.closed and not tag.broken and start == 0 and close == len(tokens) - 1)


def template_calls(text: str, *, strict: bool = False) -> tuple[DbtCall, ...]:
    """Find literal and dynamic ref/source calls; spans use Python character offsets.

    Strict mode rejects truncated, unbalanced or over-limit lexing. Unsupported
    argument expressions are marked dynamic even in strict mode; callers making
    edits must not treat them as provably unrelated.
    """
    return tuple(_calls(_tags(text, strict=strict), strict=strict))


@dataclass(frozen=True, slots=True)
class DbtDeclaration:
    kind: str
    name: str
    start: int
    end: int
    name_span: tuple[int, int]
    body_start: int
    body_end: int


def _declarations(tags: Iterable[_Tag], *, strict: bool = False) -> Iterator[DbtDeclaration]:
    pending: list[tuple[str, _Tag, _Token]] = []
    for tag in tags:
        tokens = tag.tokens
        if tag.kind != "%" or not tokens:
            continue
        command = tokens[0].text
        if command in _DECLARATIONS:
            if (tag.broken or not tag.closed or len(tokens) < 2 or not _IDENTIFIER.fullmatch(tokens[1].text)
                    or command in {"snapshot", "docs"} and len(tokens) != 2
                    or command in {"macro", "test"} and (len(tokens) < 4 or tokens[2].text != "(")):
                if strict:
                    raise DbtError(f"Malformed Jinja {command} declaration at character {tag.start + 1}.")
                continue
            pending.append((command, tag, tokens[1]))
        elif command.startswith("end") and command[3:] in _DECLARATIONS:
            if not pending or pending[-1][0] != command[3:] or len(tokens) != 1:
                if strict:
                    raise DbtError(f"Unexpected Jinja {command} at character {tag.start + 1}.")
                continue
            kind, opening, name = pending.pop()
            yield DbtDeclaration(kind, name.text, opening.start, opening.end, (name.start, name.end),
                                 opening.end, tag.start)
    if strict and pending:
        raise DbtError(f"Unclosed Jinja {pending[-1][0]} declaration.")
    for kind, opening, name in pending:
        yield DbtDeclaration(kind, name.text, opening.start, opening.end, (name.start, name.end),
                             opening.end, opening.end)


def template_declarations(text: str, *, strict: bool = False) -> tuple[DbtDeclaration, ...]:
    """Return source-ordered dbt block declarations with exact name and body spans."""
    return tuple(sorted(_declarations(_tags(text, strict=strict), strict=strict), key=lambda item: item.start))


def _resource_name(value: object) -> TypeGuard[str]:
    return (_literal(value) and len(value) <= 256 and
            not any(ord(char) < 32 for char in value))


def _variable_calls(text: str) -> Iterator[str]:
    """Recognize a literal first argument in a direct Jinja var(name[, default]) call."""
    if 'var' not in text or '{' not in text:
        return
    for tag in _tags(text):
        if not tag.closed or tag.broken or not tag.tokens:
            continue
        tokens = tag.tokens
        # Track commas at this call's depth only: defaults can be lists, mappings or calls.
        stack: list[tuple[int, int]] = []
        for i, token in enumerate(tokens):
            if token.text in _OPEN_TO_CLOSE:
                stack.append((i, 0))
            elif token.text == ',' and stack:
                start, commas = stack[-1]
                stack[-1] = start, commas + 1
            elif token.text in _CLOSERS:
                start, commas = stack.pop()
                if (token.text != ')' or not start or tokens[start - 1].text != 'var'
                        or start >= 2 and tokens[start - 2].text in {'.', '|', 'is', 'macro'}):
                    continue
                if not (i == start + 2 or commas == 1 and i >= start + 3 and tokens[start + 2].text == ','):
                    continue
                name = _string(tokens[start + 1])
                if name is not None:
                    yield name


_REF_KINDS = {"model", "seed", "snapshot"}
_NODE_KINDS = _REF_KINDS | {"test", "analysis"}
_PATH_DEFAULTS = {
    "model": ("model-paths", "models"), "seed": ("seed-paths", "seeds"),
    "snapshot": ("snapshot-paths", "snapshots"), "test": ("test-paths", "tests"),
    "analysis": ("analysis-paths", "analyses"), "macro": ("macro-paths", "macros"),
}
_MAX_PROJECT_TEXT = 32 * 1024 * 1024
_MAX_RESOURCES = 10_000
_MAX_EDGES = 40_000
_MAX_WARNINGS = 100


@dataclass(frozen=True, slots=True)
class DbtResource:
    key: str
    kind: str
    name: str
    path: str = ""
    row: int = 0
    package: str = ""
    version: str = ""
    source: str = ""
    columns: tuple[ColumnDef, ...] = ()
    relation: str = ""
    columns_complete: bool = False
    properties_path: str = ""
    properties_row: int = 0
    latest_version: str = ""
    layer: str = ""
    schema: str = ""
    database: str = ""
    artifact_relation: str = ""
    artifact_revision: str = ""
    artifact_materialized: str = ""

    @property
    def display_name(self) -> str:
        return self.name

    @property
    def label(self) -> str:
        name = f"{self.source}.{self.name}" if self.source else self.name
        package = f"{self.package}." if self.package else ""
        version = f" (v{self.version})" if self.version else ""
        return f"{package}{name}{version} [{self.kind}]"


EXPOSURE_TYPES = frozenset({"dashboard", "notebook", "analysis", "ml", "application"})
EXPOSURE_MATURITIES = frozenset({"high", "medium", "low"})


@dataclass(frozen=True, slots=True)
class DbtExposureOwner:
    name: str = ""
    email: str = ""


@dataclass(frozen=True, slots=True)
class DbtExposure:
    """First-class indexed metadata for a dbt exposure resource."""

    key: str
    name: str
    path: str = ""
    row: int = 0
    package: str = ""
    label: str = ""
    type: str = ""
    owner: DbtExposureOwner = field(default_factory=DbtExposureOwner)
    description: str = ""
    url: str = ""
    maturity: str = ""
    depends_on: tuple[str, ...] = ()
    resolved_depends_on: tuple[str, ...] = ()
    unresolved_depends_on: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()


def _exposure_dep_call(expr: str) -> tuple[str, tuple[str, ...], dict[str, str | int | float]] | None:
    """Parse a literal ref(...), source(...), or metric(...) dependency string."""
    if not isinstance(expr, str):
        return None
    stripped = expr.strip()
    if not stripped:
        return None
    wrapped = stripped if "{{" in stripped else "{{ " + stripped + " }}"
    calls = template_calls(wrapped)
    if len(calls) == 1 and not calls[0].dynamic:
        call = calls[0]
        if call.kind in {"ref", "source"}:
            return call.kind, call.args, dict(call.kwargs)
    # Also support literal metric('name') / metric('pkg', 'name') calls in exposure depends_on.
    inner = stripped
    if inner.startswith("{{") and inner.endswith("}}"):
        inner = inner[2:-2].strip()
    m = re.fullmatch(
        r"""metric\s*\(\s*(['"])([^'"]+)\1(?:\s*,\s*(['"])([^'"]+)\3)?\s*\)""",
        inner,
    )
    if m:
        args = (m.group(2), m.group(4)) if m.group(4) is not None else (m.group(2),)
        return "metric", args, {}
    return None


def _extract_exposure(key: str, item: Mapping, *, path: str, row: int, package: str) -> DbtExposure:
    raw_owner = item.get("owner")
    owner_name = ""
    owner_email = ""
    if isinstance(raw_owner, Mapping):
        if isinstance(raw_owner.get("name"), str):
            owner_name = raw_owner["name"].strip()
        if isinstance(raw_owner.get("email"), str):
            owner_email = raw_owner["email"].strip()
    raw_deps = item.get("depends_on")
    deps: list[str] = []
    if isinstance(raw_deps, list):
        deps = [str(entry).strip() for entry in raw_deps if isinstance(entry, str) and entry.strip()]
    elif isinstance(raw_deps, Mapping) and isinstance(raw_deps.get("nodes"), list):
        deps = [str(entry).strip() for entry in raw_deps["nodes"] if isinstance(entry, str) and entry.strip()]
    tags_list: list[str] = []
    cfg_map = item.get("config")
    tag_sources: tuple[Mapping, ...] = (item, cfg_map) if isinstance(cfg_map, Mapping) else (item,)
    for source_map in tag_sources:
        raw_tags = source_map.get("tags")
        if isinstance(raw_tags, str) and raw_tags.strip():
            tags_list.append(raw_tags.strip())
        elif isinstance(raw_tags, list):
            tags_list.extend(t.strip() for t in raw_tags if isinstance(t, str) and t.strip())
    return DbtExposure(
        key=key,
        name=str(item.get("name") or ""),
        path=path,
        row=row,
        package=package,
        label=item.get("label", "").strip() if isinstance(item.get("label"), str) else "",
        type=item.get("type", "").strip() if isinstance(item.get("type"), str) else "",
        owner=DbtExposureOwner(owner_name, owner_email),
        description=item.get("description", "").strip() if isinstance(item.get("description"), str) else "",
        url=item.get("url", "").strip() if isinstance(item.get("url"), str) else "",
        maturity=item.get("maturity", "").strip() if isinstance(item.get("maturity"), str) else "",
        depends_on=tuple(deps),
        tags=tuple(dict.fromkeys(tags_list)),
    )


@dataclass(frozen=True, slots=True)
class DbtTest:
    key: str
    type: str
    column: str = ""
    status: str = "unknown"
    path: str = ""
    row: int = 0


def _metadata_layer(*owners: Mapping) -> str:
    layer = ''
    for owner in owners:
        config = owner.get('config')
        for settings in (owner, config if isinstance(config, dict) else {}):
            meta = settings.get('meta', settings.get('+meta'))
            value = meta.get('layer') if isinstance(meta, dict) else None
            if _resource_name(value) and value.strip():
                layer = value
    return layer


def _resource_layer(kind: str, name: str, path: str) -> str:
    if kind != 'model':
        return {'semantic_model': 'metric', 'unit_test': 'test'}.get(kind, kind)
    name = name.casefold()
    for prefix, layer in (('stg_', 'staging'), ('int_', 'intermediate'), ('fct_', 'mart'), ('dim_', 'mart')):
        if name.startswith(prefix):
            return layer
    for part in reversed(Path(path).parent.parts):
        layer = {'staging': 'staging', 'intermediate': 'intermediate', 'marts': 'mart'}.get(part.casefold())
        if layer:
            return layer
    return 'model'


@dataclass(frozen=True, slots=True)
class DbtMacro:
    name: str
    package: str
    path: str = ""
    row: int = 0


def _latest(versions: Iterable[str]) -> str:
    def order(value: str) -> tuple[int, Decimal | str, str]:
        try:
            numeric = Decimal(value)
            if numeric.is_finite():
                return 0, numeric, value
        except InvalidOperation:
            pass
        return 1, value, value

    return max(versions, key=order, default="")


class _YamlProblem(DbtError):
    def __init__(self, message: str, offset: int | None) -> None:
        super().__init__(message)
        self.offset = offset


def _yaml_value(text: str, path: str) -> tuple[object, yaml.Node | None]:
    # Retain marks from the same bounded parse that constructed these values.
    loader = None
    try:
        loader = _UniqueLoader(text)
        node = loader.get_single_node()
        return (loader.construct_document(node) if node is not None else None), node
    except (yaml.YAMLError, RecursionError, ValueError, TypeError, OverflowError, LookupError, AttributeError) as exc:
        # PyYAML diagnostics (including invalid explicit scalar tags) may contain the full secret-bearing line.
        exc = _refine_yaml_error(text, exc)
        mark = getattr(exc, 'problem_mark', None)
        where = f' at line {mark.line + 1}, column {mark.column + 1}' if mark is not None else ''
        raise _YamlProblem(f'Invalid YAML in {path}{where}. {yaml_error_hint(exc)}',
                           mark.index if mark is not None else None) from None
    finally:
        if loader is not None:
            loader.dispose()


def _yaml_document(text: str, path: str) -> tuple[dict, yaml.Node]:
    data, node = _yaml_value(text, path)
    if not isinstance(data, dict) or not isinstance(node, yaml.MappingNode):
        raise DbtError(f'{path} must contain a YAML mapping.')
    return data, node


def _child(node: yaml.Node | None, name: str) -> yaml.Node | None:
    if isinstance(node, yaml.MappingNode):
        return next((value for key, value in node.value if isinstance(key, yaml.ScalarNode) and key.value == name), None)
    return None


def reserved_test_directory(directory: Path, roots: Iterable[Path]) -> bool:
    """Core excludes the first-level generic/ and fixtures/ subtrees of each test path."""
    return any(directory.is_relative_to(root / name) for root in roots for name in ('generic', 'fixtures'))


def _input_name(value: object) -> str:
    name = value.get('name') if isinstance(value, dict) else value
    return name if _resource_name(name) else ''


def _descriptions(root: yaml.Node, text: str) -> Iterator[tuple[int, int]]:
    # Match source spans against YAML's decoded scalar, not header comments, escapes or arbitrary meta.
    groups = {'models', 'seeds', 'snapshots', 'sources', 'analyses', 'macros', 'data_tests', 'unit_tests',
              'exposures', 'metrics', 'semantic_models', 'groups', 'saved_queries', 'functions', 'tests'}
    children = {'tables', 'columns', 'versions', 'arguments', 'measures', 'metrics', 'dimensions', 'entities'}
    seen, pending = set(), [_child(root, key) for key in groups]
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if not isinstance(key, yaml.ScalarNode):
                    continue
                if key.value == 'description' and isinstance(value, yaml.ScalarNode) and _OPEN.search(value.value):
                    first, last = value.start_mark.index, value.end_mark.index
                    if value.style in {'|', '>'}:
                        newline = re.search(r'\r\n?|\n', text[first:last])
                        if not newline:
                            continue
                        first += newline.end()
                    raw = text[first:last]
                    authored, decoded = tuple(_tags(raw)), tuple(_tags(value.value))
                    if len(authored) != len(decoded) or any(raw[a.start:a.end] != value.value[b.start:b.end]
                                                           for a, b in zip(authored, decoded)):
                        continue  # Escaped/folded Jinja has no verified source positions.
                    for tag in authored:
                        if tag.kind == '{':
                            yield first + tag.start, first + tag.end
                elif key.value in children and isinstance(value, yaml.SequenceNode):
                    pending.append(value)
        elif isinstance(node, yaml.SequenceNode):
            pending.extend(node.value)


def _columns(*owners: Mapping) -> tuple[ColumnDef, ...]:
    result: dict[str, ColumnDef] = {}
    for owner in owners:
        entries = owner.get("columns")
        if isinstance(entries, dict):  # manifest nodes key the mapping by column name
            entries = list(entries.values())
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not _resource_name(entry.get("name")):
                continue
            name = entry["name"]
            before = result.get(name, ColumnDef(name, ""))
            datatype = entry.get("data_type", before.type)
            doc = entry.get("description", before.doc)
            result[name] = ColumnDef(name, datatype[:256] if isinstance(datatype, str) else "",
                                     doc[:2048] if isinstance(doc, str) else "")
    return tuple(result.values())


def _identity(item: DbtResource) -> tuple[str, str, str, str, str]:
    return item.kind, item.package, item.source, item.name, item.version


def _artifact_relation(node: Mapping, config: Mapping, dialect: str) -> str:
    raw_relation = node.get("relation_name")
    parts = relation_parts(raw_relation, dialect=dialect) if _resource_name(raw_relation) else None
    if not _resource_name(raw_relation) or not parts or config.get("materialized") == "ephemeral":
        return ""
    if dialect == "postgres" and (database := node.get("database")):
        # Do not match a relation from another database to a local schema.table.
        if not _resource_name(database) or len(parts) == 1 or len(parts) == 3 and parts[0] != database:
            return ""
        if len(parts) == 2:
            return quote_identifier(database) + "." + raw_relation
        return raw_relation
    return raw_relation


def _artifact_revision(node: Mapping) -> str:
    code = node.get("raw_code")
    if code is None:
        code = node.get("raw_sql")
    if not isinstance(code, str) or len(code) > _MAX_TEXT:
        return ""
    return file_revision(code.replace("\r\n", "\n").strip())


@dataclass(frozen=True, slots=True)
class IndexNote:
    message: str
    path: str = ''
    revision: str = ''
    start: int | None = None

    @property
    def label(self) -> str:
        return f'dbt index  {self.message}'


class DbtIndex:
    """Draft-aware resource snapshot scoped to one DbtFiles project.

    Edges and unresolved call spans are keyed by resource key. External artifact
    nodes have empty paths; all nonempty paths are project-relative and navigable.
    """

    def __init__(self, project: DbtFiles, drafts: Mapping[str, str], *, dialect: str = 'postgres',
                 include_artifact: bool = True, target_settings: DbtTargetSettings | None = None) -> None:
        builder = _IndexBuilder(project, drafts, dialect)
        builder.discover()
        artifact_edges = builder.artifact(target_settings) if include_artifact else {}
        self.artifact_target = builder.artifact_target
        builder.project_variables()
        self._indexed_text_chars = builder.total_text
        self._indexed_calls = builder.total_calls
        self.project = project
        self.dialect = dialect
        self.package = builder.package
        self.resources = MappingProxyType(builder.resources)
        self.variables: Mapping[str, str] = MappingProxyType({name: origin for name, (_, origin) in builder.variables.items()})
        self.macros = tuple(sorted(builder.macros.values(), key=lambda item: (item.package, item.name)))
        self.description_ranges = MappingProxyType(builder.description_ranges)
        self.symbols = MappingProxyType(builder.symbols)
        self.symbol_columns = MappingProxyType(builder.symbol_columns)
        self._texts = MappingProxyType(builder.texts)
        self.properties_paths = builder.properties_paths
        by_path = defaultdict(list)
        refs, sources, metrics = defaultdict(lambda: defaultdict(list)), defaultdict(dict), defaultdict(dict)
        for item in self.resources.values():
            for path in dict.fromkeys((item.path, item.properties_path)):
                if path:
                    by_path[path].append(item)
            if item.kind in _REF_KINDS:
                refs[item.name][item.package].append(item)
            elif item.kind == "source":
                owners = sources[item.source, item.name]
                owners[item.package] = None if item.package in owners else item
            elif item.kind == "metric":
                owners = metrics[item.name]
                owners[item.package] = None if item.package in owners else item
        self._by_path = {path: tuple(items) for path, items in by_path.items()}
        self._refs = {name: {pkg: self._ref_versions(items) for pkg, items in owners.items()}
                      for name, owners in refs.items()}
        self._sources = dict(sources)
        self._metrics = dict(metrics)
        named = defaultdict(list)
        for item in self.resources.values():
            named[item.kind, item.package, item.name].append(item.key)
        up: dict[str, tuple[str, ...]] = dict.fromkeys(self.resources, ())
        down: dict[str, list[str]] = defaultdict(list)
        unresolved = {}
        total = 0
        for key in self.resources:
            targets: dict[str, None] = {}
            for call in builder.calls.get(key, ()):
                owner = self.resources[key]
                target = None if call.dynamic else self.resolve(call.kind, call.args, call.kwargs, package=owner.package)
                if target is None:
                    unresolved.setdefault(key, []).append(call)
                else:
                    targets[target.key] = None
            for kind, args, version in builder.named_inputs.get(key, ()):
                if kind == 'unit_models':
                    versions = self._refs.get(args[0], {}).get(self.package, {})
                    excluded = frozenset(args[1:])
                    enabled = [item.key for v, item in versions.items() if item is not None and item.kind == 'model'
                               and v == item.version and v not in excluded and (v or not excluded)]
                    if enabled:
                        targets.update(dict.fromkeys(enabled))
                    else:
                        builder.warn(f'{self.resources[key].path}: no indexed model version for unit test.', self.resources[key].path)
                    continue
                if kind in {"ref", "source"}:
                    target = self.resolve(kind, args, {"v": version} if version else {})
                    matches = [target.key] if target else []
                elif kind == "measure":
                    matches = builder.measures.get(args[-1], ())
                else:
                    matches = named.get((kind, args[0] if len(args) == 2 else self.package, args[-1]), ())
                if len(matches) == 1:
                    targets[matches[0]] = None
                else:
                    builder.warn(f"{self.resources[key].path}: unresolved {kind} dependency {args[-1]!r}.", self.resources[key].path)
            targets.update(dict.fromkeys(artifact_edges.get(key, ())))
            total += len(targets)
            if total > _MAX_EDGES:
                builder.warn("dbt dependency edge limit exceeded; some graph edges are omitted.")
                break
            up[key] = tuple(targets)
            for target in targets:
                down[target].append(key)
        self.upstream = MappingProxyType(up)
        self.downstream = MappingProxyType({key: tuple(down[key]) for key in self.resources})
        tests: dict[str, list[DbtTest]] = defaultdict(list)
        for key, test in builder.tests.items():
            owners = builder.test_targets.get(key)
            if owners is None:
                selectors = builder.test_inputs.get(key)
                if selectors is None:  # Singular SQL tests belong to each indexed dependency.
                    owners = up.get(key, ())
                else:
                    selected: dict[str, None] = {}
                    package = self.resources[key].package
                    for kind, args, version in selectors:
                        if kind == 'unit_models':
                            versions = self._refs.get(args[0], {}).get(package, {})
                            excluded = frozenset(args[1:])
                            selected.update((item.key, None) for v, item in versions.items()
                                            if item is not None and item.kind == 'model' and v == item.version
                                            and v not in excluded and (v or not excluded))
                        else:
                            owner = self.resolve(kind, args, {'v': version} if version else {}, package=package)
                            if owner is not None:
                                selected[owner.key] = None
                    owners = selected
            dependencies = up.get(key, ())
            for owner in owners:
                if owner in dependencies:
                    tests[owner].append(test)
        self.tests: Mapping[str, tuple[DbtTest, ...]] = MappingProxyType(
            {key: tuple(values) for key, values in tests.items()})
        self.unresolved = MappingProxyType({key: tuple(calls) for key, calls in unresolved.items()})
        exposures: dict[str, DbtExposure] = {}
        for key, raw_exp in builder.exposures.items():
            if key not in self.resources:
                continue
            resolved_keys = up.get(key, ())
            unresolved_deps: list[str] = []
            for expr in raw_exp.depends_on:
                parsed = _exposure_dep_call(expr)
                if parsed is None:
                    unresolved_deps.append(expr)
                    continue
                kind_c, args_c, kwargs_c = parsed
                target = self.resolve(kind_c, args_c, kwargs_c, package=raw_exp.package or self.package)
                if target is None:
                    unresolved_deps.append(expr)
            exposures[key] = replace(
                raw_exp,
                resolved_depends_on=resolved_keys,
                unresolved_depends_on=tuple(unresolved_deps),
            )
        self.exposures: Mapping[str, DbtExposure] = MappingProxyType(exposures)
        self.warnings = tuple(builder.warnings)
        revisions = {path: file_revision(builder.texts[path]) for path in {p for p, _ in builder.warnings.values()}
                     if path in builder.texts}
        self.warning_notes = tuple(IndexNote(message, path, revisions[path], offset) if path in revisions else IndexNote(message)
                                   for message, (path, offset) in builder.warnings.items())

    def for_path(self, path: str) -> tuple[DbtResource, ...]:
        return self._by_path.get(path, ())

    def read(self, path: str) -> str:
        """Return the indexed version, never a new disk read."""
        try:
            return self._texts[path]
        except KeyError:
            raise DbtError(f"No indexed text for {path}.") from None

    def artifact_matches(self, resource: DbtResource) -> bool:
        """True when a manifest relation matches the resource's current authored input."""
        if not resource.artifact_relation:
            return False
        if not resource.path.lower().endswith(".sql"):
            return True
        if not resource.artifact_revision:
            return True
        try:
            current = self.read(resource.path)
        except DbtError:
            return False
        return file_revision(current.replace("\r\n", "\n").strip()) == resource.artifact_revision

    def sql_files(self) -> Iterator[tuple[str, str]]:
        return ((path, text) for path, text in self._texts.items() if path.lower().endswith('.sql'))

    def missing_source(self, group: str, table: str) -> bool:
        return (_resource_name(group) and _resource_name(table) and bool(group.strip() and table.strip())
                and (group, table) not in self._sources)

    def resolve(self, kind: str, args: list | tuple, kwargs: dict, *, package: str | None = None) -> DbtResource | None:
        """Resolve literal names in project scope; return None for missing/ambiguous calls."""
        if not all(_resource_name(arg) for arg in args):
            return None
        owner = self.package if package is None else package
        if kind == "source" and len(args) == 2 and not kwargs:
            candidates = self._sources.get(tuple(args), {})
            for namespace in dict.fromkeys((self.package, owner)):
                if namespace in candidates:
                    return candidates[namespace]
            return next(iter(candidates.values())) if len(candidates) == 1 else None
        if kind == "metric" and len(args) in {1, 2} and not kwargs:
            candidates = self._metrics.get(args[-1], {})
            if len(args) == 2:
                return candidates.get(args[0])
            for namespace in dict.fromkeys((self.package, owner)):
                if namespace in candidates:
                    return candidates[namespace]
            return next(iter(candidates.values())) if len(candidates) == 1 else None
        if kind != "ref" or len(args) not in {1, 2} or len(kwargs) > 1 or set(kwargs) - {"v", "version"}:
            return None
        requested = _version(next(iter(kwargs.values()))) if kwargs else ""
        if kwargs and not requested:
            return None
        matching = self._refs.get(args[-1], {})
        if len(args) == 2:
            return matching.get(args[0], {}).get(requested)
        for namespace in dict.fromkeys((self.package, owner)):
            versions = matching.get(namespace)
            if versions is not None and requested in versions:
                return versions[requested]
        if len(matching) == 1:
            return next(iter(matching.values())).get(requested)
        return None

    @staticmethod
    def _ref_versions(entries: list[DbtResource]) -> dict[str, DbtResource | None]:
        versions: dict[str, DbtResource | None] = {}
        for item in entries:
            versions[item.version] = None if item.version in versions else item
        configured = {item.latest_version for item in entries if item.latest_version}
        if len(configured) > 1 or "" in versions and len(versions) > 1:
            versions[""] = None
        elif "" not in versions:
            latest = next(iter(configured)) if configured else _latest(versions)
            versions[""] = versions.get(latest)
        return versions

    def dependencies(self, key: str, *, direction: str = "upstream", transitive: bool = False) -> tuple[DbtResource, ...]:
        """Follow a directional graph in breadth-first order, terminating on cycles."""
        if direction not in {"upstream", "downstream"}:
            raise ValueError("direction must be upstream or downstream")
        graph = self.upstream if direction == "upstream" else self.downstream
        if not transitive:
            return tuple(self.resources[item] for item in graph.get(key, ()))
        visited, result = {key}, []
        pending = deque(graph.get(key, ()))
        while pending:
            item = pending.popleft()
            if item not in visited:
                visited.add(item)
                result.append(self.resources[item])
                pending.extend(graph[item])
        return tuple(result)


class _IndexBuilder:
    def __init__(self, project: DbtFiles, drafts: Mapping[str, str], dialect: str) -> None:
        self.project, self.drafts, self.dialect = project, drafts, dialect
        self.artifact_target: DbtTarget | None = None
        self.warnings: dict[str, tuple[str, int | None]] = {}
        self.resources: dict[str, DbtResource] = {}
        self.macros: dict[tuple[str, str], DbtMacro] = {}
        self.tests: dict[str, DbtTest] = {}
        self.test_inputs: dict[str, tuple] = {}
        self.test_targets: dict[str, tuple[str, ...]] = {}
        self.explicit_layers: dict[str, str] = {}
        self.layer_roots: dict[str, tuple[Path, ...]] = {}
        self.inline_layers: dict[str, str] = {}
        self.symbols: dict[tuple[str, str], DbtResource | None] = {}
        self.symbol_columns: dict[str, int] = {}
        self.description_ranges: dict[str, tuple[tuple[int, int], ...]] = {}
        self.exposures: dict[str, DbtExposure] = {}
        self.named_inputs: dict[str, tuple] = {}
        self.measures: dict[str, list[str]] = defaultdict(list)
        self.variables: dict[str, tuple[int, str]] = {}
        self.variable_scopes: set[str] = set()
        self.variable_owner: tuple[str, dict] | None = None
        self.texts: dict[str, str] = {}
        self.calls: dict[str, tuple[DbtCall, ...]] = {}
        self.properties_paths: tuple[str, ...] = ()
        self.total_text = self.total_calls = 0
        self._verified_paths: set[str] = set()
        self.config: dict = {}
        if (text := self.read("dbt_project.yml")) is not None:
            try:
                self.config, _ = _yaml_document(text, "dbt_project.yml")
            except DbtError as exc:
                self.warn(exc, 'dbt_project.yml')
        name = self.config.get("name")
        self.package = name if isinstance(name, str) and _IDENTIFIER.fullmatch(name) else ""
        if not self.package:
            self.warn('dbt_project.yml needs a literal package name; local unqualified references remain available.', 'dbt_project.yml')
        self.excluded = set(project.excluded)
        for key in ("target-path", "log-path", "packages-install-path"):
            if key in self.config:
                try:
                    self.excluded.add(self.directory(self.config[key]))
                except (DbtError, OSError) as exc:
                    self.warn(f"Invalid {key}: {exc}", 'dbt_project.yml')

    def warn(self, message: str | DbtError, path: str = '', offset: int | None = None) -> None:
        if len(self.warnings) < _MAX_WARNINGS:
            self.warnings[str(message)[:500]] = path, message.offset if isinstance(message, _YamlProblem) else offset
        else:
            self.warnings.setdefault('Additional dbt index warnings omitted.', ('', None))

    def read(self, path: str) -> str | None:
        if path in self.texts:
            return self.texts[path]
        if self.total_text >= _MAX_PROJECT_TEXT:
            self.warn("dbt index text limit exceeded; some files were omitted.")
            return None
        try:
            if path in self._verified_paths:
                text = (
                    self.drafts[path]
                    if path in self.drafts
                    else self.project._read_file(self.project.root / path, path, compute_revision=False).text
                )
            else:
                self.project.editable_path(path)
                text = (
                    self.drafts[path]
                    if path in self.drafts
                    else self.project.read(path, compute_revision=False).text
                )
            if len(text) > _MAX_TEXT:
                raise DbtError(f"{path} exceeds the dbt index file limit.")
        except (DbtError, OSError) as exc:
            self.warn(str(exc))
            return None
        if self.total_text + len(text) > _MAX_PROJECT_TEXT:
            self.warn("dbt index text limit exceeded; some files were omitted.")
            return None
        self.total_text += len(text)
        self.texts[path] = text
        return text

    def directory(self, value: str) -> Path:
        path = self.project._path(value)
        if path.exists() and not path.is_dir():
            raise DbtError(f"Not a directory: {value}")
        return path.relative_to(self.project.root)

    def roots(self, key: str, default: str) -> tuple[Path, ...]:
        configured = self.config.get(key, [default])
        if not isinstance(configured, list):
            self.warn(f"{key} must be a list of relative directories; using {default!r}.", 'dbt_project.yml')
            configured = [default]
        if len(configured) > 128:
            self.warn(f"{key} exceeds the configured directory limit.", 'dbt_project.yml')
            configured = configured[:128]
        result = []
        for value in configured:
            try:
                path = self.directory(value)
                if not self.project._visible(self.project.root / path / "_") or any(
                        path.is_relative_to(excluded) for excluded in self.excluded):
                    raise DbtError(f"Directory is outside editable project paths: {value}")
            except (DbtError, OSError) as exc:
                self.warn(f"Invalid {key}: {exc}", 'dbt_project.yml')
                continue
            if path not in result:
                result.append(path)
        if not result and configured and configured != [default]:
            return self.roots_default(key, default)
        return tuple(result)

    def roots_default(self, key: str, default: str) -> tuple[Path, ...]:
        try:
            path = self.directory(default)
            if not any(path.is_relative_to(ignore) for ignore in self.excluded):
                return (path,)
        except (DbtError, OSError) as exc:
            self.warn(f"Invalid default {key}: {exc}", 'dbt_project.yml')
        return ()

    def entries(self, data: dict, node: yaml.Node | None, group: str, path: str) -> Iterator[tuple[dict, yaml.Node | None]]:
        if group not in data:
            return
        items, marks = data[group], _child(node, group)
        if not isinstance(items, list):
            self.warn(f"{path}: {group} must be a list of mappings.", path, marks.start_mark.index if marks else None)
            return
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                self.warn(f"{path}: invalid {group} entry #{i + 1}.", path,
                          marks.value[i].start_mark.index if isinstance(marks, yaml.SequenceNode) else None)
                continue
            yield item, marks.value[i] if isinstance(marks, yaml.SequenceNode) and i < len(marks.value) else None

    def enabled(self, owner: dict, path: str, inherit: bool = True) -> bool:
        config = owner.get("config", {})
        if not isinstance(config, dict):
            self.warn(f"{path}: resource config must be a mapping.", path)
            config = {}
        enabled = config.get("enabled", owner.get("enabled", inherit))
        if not isinstance(enabled, bool):
            self.warn(f"{path}: dynamic or invalid enabled flag; using inherited value.", path)
            return inherit
        return enabled

    def add(self, kind: str, name: str, path: str, *, row: int = 0, source: str = "", version: str = "",
            props: tuple[str, int] = ("", 0), columns: tuple[ColumnDef, ...] = (), latest: str = "",
            relation: str = "", columns_complete: bool = False, calls: Iterable[DbtCall] = (),
            inputs: Iterable[tuple[str, tuple[str, ...], str]] = (), metadata: tuple[Mapping, ...] = (),
            location: int | None = None) -> str | None:
        key = f"{kind}:{path}:{row}:{(source, name, version)!r}" + (f':{location}' if location is not None else '')
        if key in self.resources:
            self.warn(f"{path}: duplicate {kind} {name!r}.", path)
            return
        if len(self.resources) >= _MAX_RESOURCES:
            self.warn("dbt resource limit exceeded; some resources were omitted.")
            return
        layer = self.local_layer(kind, path, metadata)
        parts = relation_parts(relation, dialect=self.dialect) if relation else ()
        schema = parts[-2] if parts and len(parts) >= 2 else ''
        database = parts[-3] if parts and len(parts) >= 3 else ''
        self.resources[key] = DbtResource(key, kind, name, path, row, self.package, version, source,
                                          columns, relation, columns_complete, *props, latest,
                                          layer or _resource_layer(kind, name, path), schema, database)
        if layer:
            self.explicit_layers[key] = layer
        if kind in {'test', 'unit_test'}:
            self.tests[key] = DbtTest(key, 'singular' if kind == 'test' else 'unit', path=path, row=row)
        remaining = _MAX_EDGES - self.total_calls
        recorded = []
        for call in calls:
            if not remaining:
                self.warn("dbt call limit exceeded; some dependencies were omitted.")
                break
            recorded.append(call)
            remaining -= 1
        if recorded:
            self.total_calls += len(recorded)
            self.calls[key] = tuple(recorded)
        named = []
        for dependency in inputs:
            if self.total_calls >= _MAX_EDGES:
                self.warn("dbt call limit exceeded; some dependencies were omitted.")
                break
            named.append(dependency)
            self.total_calls += 1
        if named:
            self.named_inputs[key] = tuple(named)
        return key

    def local_layer(self, kind: str, path: str, metadata: tuple[Mapping, ...]) -> str:
        layer = ''
        settings = self.config.get({'analysis': 'analyses'}.get(kind, kind + 's'))
        roots = self.layer_roots.get(kind, ())
        relative = Path(path)
        root = max((root for root in roots if relative.is_relative_to(root)),
                   key=lambda root: len(root.parts), default=None)
        if isinstance(settings, dict) and root is not None:
            for part in (self.package, *relative.relative_to(root).with_suffix('').parts):
                layer = _metadata_layer(settings) or layer
                settings = settings.get(part)
                if not isinstance(settings, dict):
                    break
            if isinstance(settings, dict):
                layer = _metadata_layer(settings) or layer
        layer = _metadata_layer(*metadata) or layer
        if path in self.inline_layers:
            return self.inline_layers[path] or layer
        inline = ''
        text = self.texts.get(path, '')
        if path.lower().endswith('.sql') and 'config' in text:
            for tag in _tags(text):
                tokens = tag.tokens
                if (tag.closed and not tag.broken and tag.kind == '{' and len(tokens) >= 3
                        and tokens[0].text == 'config' and tokens[1].text == '(' and tokens[-1].text == ')'):
                    try:
                        call = ast.parse(text[tokens[0].start:tokens[-1].end], mode='eval').body
                    except (SyntaxError, ValueError, RecursionError):
                        continue
                    if isinstance(call, ast.Call):
                        for keyword in call.keywords:
                            if keyword.arg == 'meta':
                                try:
                                    meta = ast.literal_eval(keyword.value)
                                except (ValueError, TypeError, RecursionError):
                                    continue
                                inline = _metadata_layer({'meta': meta}) or inline
        self.inline_layers[path] = inline
        return inline or layer

    def variable(self, name: object, path: str, priority: int) -> None:
        if not isinstance(name, str) or not _resource_name(name) or not name.isprintable() or not name.strip():
            return
        origin = priority, path
        previous = self.variables.get(name)
        if previous is None and len(self.variables) >= _MAX_RESOURCES:
            self.warn('dbt variable limit exceeded; some variables were omitted.')
        elif previous is None or origin < previous:
            self.variables[name] = origin

    def yaml_variables(self, path: str, data: object) -> None:
        # The loader bounded the graph. Visit aliases once per context; a dictionary-valued
        # variable may itself contain a key named "vars" without declaring more variables.
        seen: set[tuple[int, bool]] = set()

        def visit(value: object, declarations: bool) -> None:
            key = id(value), declarations
            if key in seen:
                return
            seen.add(key)
            if isinstance(value, str):
                for name in _variable_calls(value):
                    self.variable(name, path, 2)
            elif isinstance(value, list):
                for item in value:
                    visit(item, declarations)
            elif isinstance(value, dict):
                for name, item in value.items():
                    visit(name, False)
                    if declarations and name == 'vars' and isinstance(item, dict):
                        for declared in item:
                            self.variable(declared, path, 1)
                    else:
                        visit(item, declarations)

        # A standalone vars.yml can be passed directly to dbt's --vars option.
        if isinstance(data, dict) and 'vars' not in data and Path(path).stem.casefold() in {'vars', 'variables'}:
            for name in data:
                self.variable(name, path, 1)
        else:
            visit(data, path != 'dbt_project.yml')

    @staticmethod
    def dependency_scopes(data: object, locals_: set[Path]) -> Iterator[str]:
        if not isinstance(data, dict):
            return
        for group in ('projects', 'packages'):
            entries = data.get(group)
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                name = item.get('name')
                if name is None and isinstance(registry := item.get('package'), str):
                    name = registry.rsplit('/', 1)[-1]
                if name is None and isinstance(local := item.get('local'), str):
                    locals_.add(Path(local))
                if isinstance(name, str) and _IDENTIFIER.fullmatch(name):
                    yield name

    def discover(self) -> None:
        roots = {kind: self.roots(*settings) for kind, settings in _PATH_DEFAULTS.items()}
        self.layer_roots = roots
        root_kinds: dict[Path, set[str]] = defaultdict(set)
        for kind, directories in roots.items():
            for directory in directories:
                root_kinds[directory].add(kind)
        docs_roots = (set(self.roots('docs-paths', 'models')) if 'docs-paths' in self.config else
                      set(root_kinds) | set(self.roots('function-paths', 'functions')))
        ignored = DbtIgnore(self.project, self.drafts, warn=self.warn)
        try:
            disk_paths = set(self.project.ai_paths(ignore_directory=ignored.git_ignored))
        except DbtError as exc:
            self.warn(str(exc))
            disk_paths = set()
        self._verified_paths = disk_paths
        paths = set(disk_paths)
        if len(self.drafts) > _MAX_RESOURCES:
            self.warn("Too many dbt drafts; new draft-only files were omitted.")
        else:
            paths.update(p for p in self.drafts if self.project.is_ai_readable(p))
        nested = {Path(p).parent for p in paths if p.endswith('/dbt_project.yml') and Path(p).as_posix() == p
                  and not Path(p).is_absolute() and '..' not in Path(p).parts}
        other_yaml = []
        files: dict[str, list[str]] = defaultdict(list)
        props = []
        order = ("snapshot", "seed", "macro", "test", "analysis", "model")
        for value in sorted(paths):
            if value in {"dbt_project.yml", "vars.yml"}:
                continue
            path = Path(value)
            suffix = path.suffix.lower()
            if suffix not in {".sql", ".py", ".md", ".csv", ".yml", ".yaml"} or any(
                    path.is_relative_to(ignore) for ignore in self.excluded):
                continue
            kinds = {kind: len(parent.parts) for parent in reversed(path.parents) for kind in root_kinds.get(parent, ())}
            is_doc = suffix == '.md' and any(parent in docs_roots for parent in path.parents)
            if not kinds and not is_doc and suffix not in {'.yml', '.yaml'}:
                continue
            if any(parent in nested for parent in path.parents):
                continue
            if value not in disk_paths:
                try:
                    if value != self.project.editable_path(value).relative_to(self.project.root).as_posix():
                        raise DbtError(f"Use the canonical project-relative path: {value}")
                except (DbtError, OSError) as exc:
                    self.warn(str(exc))
                    continue
            if ignored.match_file(value):
                continue
            if suffix in {".yml", ".yaml"}:
                (props if kinds else other_yaml).append(value)
            elif is_doc:
                files['doc'].append(value)
            elif suffix == ".csv" and "seed" in kinds:
                files["seed"].append(value)
            elif suffix == ".py" and "model" in kinds:
                files["model"].append(value)
            elif suffix == ".sql":
                kind = max((kind for kind in order if kind in kinds and kind != "seed"), key=kinds.__getitem__, default=None)
                if kind and not (kind == 'test' and reserved_test_directory(path.parent, roots['test'])):
                    files[kind].append(value)

        self.properties_paths = tuple(props)
        scopes = self.variable_scopes
        scopes.add(self.package)
        local_dependencies: set[Path] = set()
        dependency_files = {'packages.yml', 'dependencies.yml', 'package-lock.yml'}
        model_stems: dict[str, list[str]] = defaultdict(list)
        for path in files["model"]:
            model_stems[Path(path).stem].append(path)
        claimed: set[str] = set()
        model_specs = []
        properties: dict[tuple[str, str], tuple[str, int, dict]] = {}
        for path in props:
            if (text := self.read(path)) is None:
                continue
            try:
                data, node = _yaml_value(text, path)
            except DbtError as exc:
                self.warn(exc, path)
                continue
            self.yaml_variables(path, data)
            if path in dependency_files:
                scopes.update(self.dependency_scopes(data, local_dependencies))
            if not isinstance(data, dict) or not isinstance(node, yaml.MappingNode):
                self.warn(f'{path} must contain a YAML mapping.', path)
                continue
            self.add_sources(path, data, node)
            self.description_ranges[path] = tuple(_descriptions(node, text))
            self.add_consumers(path, data, node)
            for item, mark in self.entries(data, node, "models", path):
                name = item.get("name")
                if not _resource_name(name):
                    self.warn(f"{path}: model names must be literal strings.", path, mark.start_mark.index if mark else None)
                    continue
                row = mark.start_mark.line if mark else 0
                versions = list(self.entries(item, mark, "versions", path))
                if not versions:
                    versions = [(None, mark)]
                latest = _version(item.get("latest_version"))
                declared = {_version(version.get("v")) for version, _ in versions if version is not None} - {""}
                if declared and not latest:
                    if "latest_version" in item:
                        self.warn(f"{path}: invalid latest_version on {name!r}.", path, mark.start_mark.index if mark else None)
                    latest = _latest(declared)
                if latest and latest not in declared:
                    self.warn(f"{path}: latest_version {latest!r} for {name!r} is not declared.", path, mark.start_mark.index if mark else None)
                for spec, spec_mark in versions:
                    version = _version(spec.get("v")) if spec is not None else ""
                    if spec is not None and not version:
                        self.warn(f"{path}: invalid version on {name!r}.", path, spec_mark.start_mark.index if spec_mark else None)
                        continue
                    defined = spec.get("defined_in", f"{name}_v{version}") if spec is not None else name
                    model = self.find_model(defined, path, model_stems)
                    if model is None and spec is not None and "defined_in" not in spec and version == latest:
                        model = self.find_model(name, path, model_stems)
                    if model is None:
                        self.warn(f"{path}: no unique file for model {name!r} (defined in {defined!r}).", path, mark.start_mark.index if mark else None)
                        continue
                    if model in claimed:
                        self.warn(f"{path}: multiple model declarations claim {model}.", path, mark.start_mark.index if mark else None)
                    claimed.add(model)
                    if self.enabled(spec or {}, path, self.enabled(item, path)):
                        if len(model_specs) < _MAX_RESOURCES:
                            model_specs.append((model, name, path, row, version, latest, item, spec or {}))
                        else:
                            self.warn("dbt resource limit exceeded; some model versions were omitted.")

            for group, kind in (("seeds", "seed"), ("snapshots", "snapshot"), ("analyses", "analysis"),
                                ("data_tests", "test"), ("tests", "test")):
                for item, mark in self.entries(data, node, group, path):
                    name = item.get("name")
                    if not _resource_name(name):
                        self.warn(f"{path}: {kind} names must be literal strings.", path, mark.start_mark.index if mark else None)
                        continue
                    row = mark.start_mark.line if mark else 0
                    if kind == "snapshot" and "relation" in item:
                        if not self.enabled(item, path):
                            continue
                        relation = item["relation"]
                        calls = ()
                        if isinstance(relation, str) and len(relation) <= 8192:
                            # YAML-decoded relation expressions are dependencies, not editable SQL spans.
                            calls = template_calls(relation if _OPEN.search(relation) else "{{ " + relation + " }}")
                        else:
                            self.warn(f"{path}: invalid relation on snapshot {name!r}.", path, mark.start_mark.index if mark else None)
                        self.add(kind, name, path, row=row, columns=_columns(item), calls=calls, metadata=(item,))
                    elif (kind, name) not in properties:
                        properties[kind, name] = path, row, item
                    else:
                        self.warn(f"{path}: multiple properties entries for {kind} {name!r}.", path, mark.start_mark.index if mark else None)

        scanned: dict[str, tuple[DbtCall, ...]] = {}
        base_columns: dict[int, tuple[ColumnDef, ...]] = {}
        for model, name, props_path, row, version, latest, item, spec in model_specs:
            if not spec.get("columns"):
                # Versions normally inherit the same declared column metadata.
                columns = base_columns.get(id(item))
                if columns is None:
                    columns = base_columns[id(item)] = _columns(item)
            else:
                columns = _columns(item, spec)
            if model not in scanned:
                scanned[model] = self.file_calls(model)
            self.add("model", name, model, version=version, latest=latest, props=(props_path, row),
                     columns=columns, calls=scanned[model], metadata=(item, spec))
        for path in files["model"]:
            if path not in claimed:
                name = Path(path).stem
                if _resource_name(name):
                    self.add("model", name, path, calls=self.file_calls(path))

        for path in files["seed"]:
            name = Path(path).stem
            props_path, row, item = properties.get(("seed", name), ("", 0, {}))
            if _resource_name(name) and self.enabled(item, props_path):
                header = self.seed_header(path, item, roots["seed"])
                described = {col.name: col for col in _columns(item)}
                columns = tuple(described.get(col, ColumnDef(col, "")) for col in header) or tuple(described.values())
                self.add('seed', name, path, props=(props_path, row), columns=columns,
                         columns_complete=bool(header), metadata=(item,))

        for kind in ("macro", "doc", "snapshot", "test", "analysis"):
            for path in files[kind]:
                self.add_sql(kind, path, properties)

        # Index standalone YAML after resources so an unrelated large file cannot displace model text.
        for path in other_yaml:
            if (text := self.read(path)) is None:
                continue
            try:
                data, _ = _yaml_value(text, path)
            except DbtError as exc:
                self.warn(exc, path)
                continue
            self.yaml_variables(path, data)
            if path in dependency_files:
                scopes.update(self.dependency_scopes(data, local_dependencies))
        # Only a confined, declared local dependency's project name identifies a package scope.
        for directory in sorted(local_dependencies & nested):
            path = (directory / 'dbt_project.yml').as_posix()
            if (any(directory.is_relative_to(excluded) for excluded in self.excluded) or ignored.match_file(path)
                    or (text := self.read(path)) is None):
                continue
            try:
                name = _yaml_document(text, path)[0].get('name')
            except DbtError as exc:
                self.warn(exc, path)
                continue
            if isinstance(name, str) and _IDENTIFIER.fullmatch(name):
                scopes.add(name)
        config = {} if ignored.match_file('dbt_project.yml') else self.config
        # Never mine variable values for names. Project hooks outside vars remain useful hints.
        self.yaml_variables('dbt_project.yml', {k: v for k, v in config.items() if k != 'vars'})
        separate = None
        if 'vars.yml' in paths and not ignored.match_file('vars.yml'):
            text = self.read('vars.yml')
            if text is None:
                return
            try:
                separate = _yaml(text, Path('vars.yml'), allow_empty=True)
            except DbtError as exc:
                self.warn(exc, 'vars.yml')
                return
        try:
            self.variable_owner = _variable_owner(config, separate)
        except DbtError as exc:
            self.warn(exc, 'vars.yml' if separate is not None else 'dbt_project.yml')

    def project_variables(self) -> None:
        if self.variable_owner is None:
            return
        path, variables = self.variable_owner
        scopes = self.variable_scopes
        scopes.update(item.package for item in self.resources.values())
        scopes.update(item.package for item in self.macros.values())
        for name, value in variables.items():
            if name == self.package and isinstance(value, dict):
                for declared in value:
                    self.variable(declared, path, 0)
            elif name not in scopes or not isinstance(value, dict):
                self.variable(name, path, 0)
        # An inferred reference is not evidence that another package's var is in scope.
        for name, value in variables.items():
            if name in scopes and isinstance(value, dict):
                if name in self.variables and self.variables[name][0] != 0:
                    del self.variables[name]
                if name != self.package:
                    for declared in value:
                        if declared in self.variables and self.variables[declared][0] != 0:
                            del self.variables[declared]

    def find_model(self, value: object, props: str, stems: Mapping[str, list[str]]) -> str | None:
        try:
            if not _resource_name(value):
                return None
            requested = self.project._path(value).relative_to(self.project.root)
        except (DbtError, OSError):
            return None
        stem = requested.stem if requested.suffix.lower() in {".sql", ".py"} else requested.name
        matches = stems.get(stem, ())
        if len(matches) == 1 and requested.parent == Path(".") and requested.suffix.lower() not in {".sql", ".py"}:
            return matches[0]
        if requested.parent != Path("."):
            parents = {requested.parent, Path(props).parent / requested.parent}
            matches = [path for path in matches if Path(path).parent in parents]
        if requested.suffix.lower() in {".sql", ".py"}:
            matches = [path for path in matches if Path(path).suffix.lower() == requested.suffix.lower()]
        local = [path for path in matches if Path(path).parent == Path(props).parent]
        return local[0] if len(local) == 1 else matches[0] if len(matches) == 1 else None

    def add_sources(self, path: str, data: dict, node: yaml.Node) -> None:
        for source, mark in self.entries(data, node, "sources", path):
            group = source.get("name")
            if not _resource_name(group):
                self.warn(f"{path}: source names must be literal strings.", path, mark.start_mark.index if mark else None)
                continue
            source_enabled = self.enabled(source, path)
            for table, table_mark in self.entries(source, mark, "tables", path):
                name = table.get("name")
                if not _resource_name(name):
                    self.warn(f"{path}: source table names must be literal strings.", path, table_mark.start_mark.index if table_mark else None)
                    continue
                if not self.enabled(table, path, source_enabled):
                    continue
                row = table_mark.start_mark.line if table_mark else mark.start_mark.line if mark else 0
                self.add("source", name, path, row=row, source=group, columns=_columns(table),
                         relation=self.source_relation(source, table, path), metadata=(source, table))
                self.add_tests(table, table_mark, path, ('source', (group, name), ''))

    def add_consumers(self, path: str, data: dict, node: yaml.Node) -> None:
        def add_metric(item, mark, semantic=''):
            name = item.get('name')
            if not _resource_name(name) or not self.enabled(item, path):
                return
            params = item.get('type_params', item)
            inputs = []
            if semantic and item.get('type', 'simple') == 'simple':
                inputs.append(('semantic_model', (semantic,), ''))
            if isinstance(params, dict):
                for field, kind in (('measure', 'measure'), ('numerator', 'metric'), ('denominator', 'metric'),
                                    ('base_metric', 'metric'), ('conversion_metric', 'metric')):
                    if dep := _input_name(params.get(field)):
                        inputs.append((kind, (dep,), ''))
                conversion = params.get('conversion_type_params')
                if isinstance(conversion, dict):
                    for field in ('base_measure', 'conversion_measure'):
                        if dep := _input_name(conversion.get(field)):
                            inputs.append(('measure', (dep,), ''))
                metrics = params.get('metrics', params.get('input_metrics', []))
                if isinstance(metrics, list):
                    inputs.extend(('metric', (dep,), '') for metric in metrics if (dep := _input_name(metric)))
            if 'model' in item:
                inputs.extend(self.literal_inputs([item['model']], path))
            self.add('metric', name, path, row=mark.start_mark.line if mark else 0, inputs=inputs, metadata=(item,))

        for item, mark in self.entries(data, node, 'exposures', path):
            if _resource_name(item.get('name')) and self.enabled(item, path):
                row_no = mark.start_mark.line if mark else 0
                key = self.add('exposure', item['name'], path, row=row_no,
                               inputs=self.literal_inputs(item.get('depends_on', []), path), metadata=(item,))
                if key:
                    self.exposures[key] = _extract_exposure(key, item, path=path, row=row_no, package=self.package)
        for item, mark in self.entries(data, node, 'semantic_models', path):
            if not _resource_name(item.get('name')) or not self.enabled(item, path):
                continue
            key = self.add('semantic_model', item['name'], path, row=mark.start_mark.line if mark else 0,
                           inputs=self.literal_inputs([item.get('model')], path), metadata=(item,))
            if key:
                for measure, place in self.entries(item, mark, 'measures', path):
                    if name := _input_name(measure):
                        self.measures[name].append(key)
                        if measure.get('create_metric') is True:
                            self.add('metric', name, path, row=place.start_mark.line if place else 0,
                                     inputs=[('semantic_model', (item['name'],), '')], metadata=(item, measure))
        for item, mark in self.entries(data, node, 'metrics', path):
            add_metric(item, mark)
        for group in ('models', 'seeds', 'snapshots'):
            for item, mark in self.entries(data, node, group, path):
                if not _resource_name(item.get('name')) or not self.enabled(item, path):
                    continue
                owner = ('ref', (self.package, item['name']), '')
                versions = list(self.entries(item, mark, 'versions', path))
                if not versions:
                    self.add_tests(item, mark, path, owner)
                for spec, place in versions:
                    if (version := _version(spec.get('v'))) and self.enabled(spec, path):
                        self.add_tests(spec, place, path, (*owner[:2], version), inherited=(item, mark))
                semantic = item.get('semantic_model')
                if group == 'models' and (semantic is True or isinstance(semantic, dict)):
                    name = semantic.get('name', item['name']) if isinstance(semantic, dict) else item['name']
                    if _resource_name(name) and (not isinstance(semantic, dict) or self.enabled(semantic, path)):
                        self.add('semantic_model', name, path, row=mark.start_mark.line if mark else 0, inputs=[owner],
                                 metadata=(item, semantic) if isinstance(semantic, dict) else (item,))
                        for metric, place in self.entries(item, mark, 'metrics', path):
                            add_metric(metric, place, name)
        for item, mark in self.entries(data, node, 'unit_tests', path):
            unit_name, model = item.get('name'), item.get('model')
            if not (_resource_name(unit_name) and _resource_name(model) and self.enabled(item, path)):
                continue
            rule = item.get('versions')
            inputs: list[tuple[str, tuple[str, ...], str]]
            if rule is None:
                inputs = [('unit_models', (model,), '')]
            elif (isinstance(rule, dict) and len(rule) == 1 and (mode := next(iter(rule))) in {'include', 'exclude'}
                  and isinstance(rule[mode], list) and rule[mode] and all(_version(v) for v in rule[mode])):
                versions = tuple(_version(v) for v in rule[mode])
                inputs = ([('ref', (self.package, model), v) for v in versions] if mode == 'include' else
                          [('unit_models', (model, *versions), '')])
            else:
                self.warn(f'{path}: unsupported model version selection for unit test.', path, mark.start_mark.index if mark else None)
                continue
            owners = tuple(inputs)
            inputs.extend(self.literal_inputs([entry.get('input') for entry, _ in
                                               self.entries(item, mark, 'given', path) if entry.get('input') != 'this'], path))
            key = self.add('unit_test', unit_name, path, row=mark.start_mark.line if mark else 0, inputs=inputs, metadata=(item,))
            if key:
                self.test_inputs[key] = owners

    def literal_inputs(self, values: object, path: str) -> Iterator[tuple[str, tuple[str, ...], str]]:
        if not isinstance(values, list):
            self.warn(f'{path}: dynamic dependency list; lineage is partial.', path)
            return
        for value in values:
            if isinstance(value, str) and len(value) <= 8192:
                expression = value.strip()
                if not _OPEN.search(expression):
                    expression = '{{ ' + expression + ' }}'
                tags = tuple(_tags(expression))
                if len(tags) == 1:
                    tag = tags[0]
                    t = tag.tokens
                    if (tag.start == 0 and tag.end == len(expression) and tag.closed and not tag.broken
                            and tag.kind == '{' and len(t) >= 4 and t[0].text in {'ref', 'source', 'metric'}
                            and t[1].text == '(' and t[-1].text == ')'):
                        parsed = _static_call(t[0].text, t[2:-1])
                        if parsed:
                            args, kwargs, _ = parsed
                            yield t[0].text, args, _version(next(iter(kwargs.values()))) if kwargs else ''
                            continue
            self.warn(f'{path}: nonliteral or unsupported dependency; lineage is partial.', path)

    def add_tests(self, item: dict, mark: yaml.Node | None, path: str, owner: tuple,
                  *, inherited: tuple[dict, yaml.Node | None] | None = None) -> None:
        def tests(container, place, column=''):
            for field in ('tests', 'data_tests'):
                values, marks = container.get(field), _child(place, field)
                if not isinstance(values, list) or not isinstance(marks, yaml.SequenceNode):
                    continue
                for value, loc in zip(values, marks.value):
                    name, options = value, {}
                    if isinstance(value, dict) and len(value) == 1:
                        name, options = next(iter(value.items()))
                        options = {} if options is None else options
                    if not _resource_name(name) or not isinstance(options, dict) or not self.enabled(options, path):
                        continue
                    args = options.get('arguments', options)
                    dependencies = [owner]
                    if name.rsplit('.', 1)[-1] == 'relationships' and isinstance(args, dict) and 'to' in args:
                        dependencies.extend(self.literal_inputs([args['to']], path))
                    label = options.get('name') or f"{name} on {'.'.join(owner[1])}{'.' + column if column else ''}"
                    if owner[2] and _resource_name(label):
                        label += f' (v{owner[2]})'
                    if _resource_name(label):
                        key = self.add('test', label, path, row=loc.start_mark.line, inputs=dependencies,
                                       metadata=(options,), location=loc.start_mark.index)
                        if key:
                            self.tests[key] = DbtTest(key, name, column, path=path, row=loc.start_mark.line)
                            self.test_inputs[key] = (owner,)

        if inherited is not None:
            base, base_mark = inherited
            if not {'data_tests', 'tests'} & item.keys():
                tests(base, base_mark)
            columns = item.get('columns', [])
            filters = ([entry for entry in columns if isinstance(entry, dict) and {'include', 'exclude'} & entry.keys()]
                       if isinstance(columns, list) else [])
            rule = filters[0] if len(filters) == 1 else {}
            include = rule.get('include', '*') if len(filters) <= 1 and isinstance(columns, list) else None
            exclude = rule.get('exclude', [])
            overrides = {entry['name'] for entry in columns if isinstance(entry, dict)
                         and _resource_name(entry.get('name'))} if isinstance(columns, list) else set()
            if (include == '*' or isinstance(include, list)) and isinstance(exclude, list):
                for col, place in self.entries(base, base_mark, 'columns', path):
                    name = col.get('name')
                    if (_resource_name(name) and name not in overrides
                            and (include == '*' or name in include) and name not in exclude):
                        tests(col, place, name)
            else:
                self.warn(f'{path}: unsupported version column selection; test lineage is partial.', path, mark.start_mark.index if mark else None)
        tests(item, mark)
        for col, place in self.entries(item, mark, 'columns', path):
            if _resource_name(col.get('name')):
                tests(col, place, col['name'])

    def source_relation(self, source: dict, table: dict, path: str) -> str:
        parts = {"database": source.get("database"), "schema": source.get("schema", source["name"]),
                 "identifier": table.get("identifier", table["name"])}
        quoting = {}
        for owner in (self.config, source, table):
            policy = owner.get("quoting", {})
            if not isinstance(policy, dict) or any(not isinstance(value, bool) for value in policy.values()):
                self.warn(f"{path}: source quoting must use literal booleans.", path)
                return ""
            quoting.update(policy)
        result = []
        for key, value in parts.items():
            if value is None and key == "database":
                continue
            if not _resource_name(value):
                return ""
            identifier = quote_identifier(value) if quoting.get(key, True) else value
            if len(relation_parts(identifier, dialect=self.dialect) or ()) != 1:
                return ""
            result.append(identifier)
        return ".".join(result)

    def seed_header(self, path: str, item: dict, roots: tuple[Path, ...]) -> tuple[str, ...]:
        text = self.read(path)
        if text is None:
            return ()
        settings = self.config.get("seeds")
        delimiter = ","
        if isinstance(settings, dict):
            relative = Path(path)
            root = max((root for root in roots if relative.is_relative_to(root)), key=lambda root: len(root.parts))
            for part in (self.package, *relative.relative_to(root).with_suffix("").parts):
                delimiter = settings.get("+delimiter", delimiter)
                settings = settings.get(part)
                if not isinstance(settings, dict):
                    break
            if isinstance(settings, dict):
                delimiter = settings.get("+delimiter", delimiter)
        if isinstance(item.get("config"), dict):
            delimiter = item["config"].get("delimiter", delimiter)
        if not isinstance(delimiter, str) or len(delimiter) != 1:
            self.warn(f"{path}: seed delimiter is not a literal character.", path)
            return ()
        try:
            sample = io.StringIO(text[:65_537], newline="")
            header = next(csv.reader(sample, delimiter=delimiter, strict=True), [])
            if sample.tell() >= 65_536 and len(text) > 65_536:
                raise csv.Error("seed header exceeds the analysis limit")
        except (TypeError, csv.Error):
            self.warn(f"{path}: cannot parse the seed CSV header.", path, 0)
            return ()
        if (len(header) > 2_000 or not all(_resource_name(name) for name in header)
                or len(set(header)) != len(header)):
            self.warn(f"{path}: invalid or duplicate seed column names.", path, 0)
            return ()
        return tuple(header)

    def file_calls(self, path: str) -> tuple[DbtCall, ...]:
        if Path(path).suffix.lower() != ".sql" or (text := self.read(path)) is None:
            return ()
        return tuple(_calls(self.sql_tags(path, text)))

    def sql_tags(self, path: str, text: str) -> tuple[_Tag, ...]:
        try:
            return tuple(_tags(text, strict=True))
        except DbtError as exc:
            self.warn(f"{path}: {exc} Dependencies may be incomplete.", path)
            return tuple(_tags(text))

    def add_sql(self, kind: str, path: str, properties: Mapping[tuple[str, str], tuple[str, int, dict]]) -> None:
        text = self.read(path)
        if text is None:
            return
        tags = self.sql_tags(path, text)
        decls = sorted(_declarations(tags), key=lambda item: item.start)
        newlines = [match.end() for match in re.finditer(r"\r\n?|\n", text)] if decls else []
        if kind in {'macro', 'doc'}:
            closing = {tag.start for tag in tags if tag.kind == '%' and tag.tokens and
                       tag.tokens[0].text in {'endmacro', 'enddocs'}}
            for decl in decls:
                if decl.kind == ('docs' if kind == 'doc' else 'macro') and decl.body_end in closing:
                    row = bisect_right(newlines, decl.name_span[0])
                    symbol = kind, decl.name
                    if symbol in self.symbols:
                        self.symbols[symbol] = None
                        if kind == 'macro':
                            self.macros.pop((self.package, decl.name), None)
                        self.warn(f'{path}: ambiguous {kind} {decl.name!r}.', path, decl.name_span[0])
                    elif key := self.add(kind, decl.name, path, row=row):
                        self.symbols[symbol] = self.resources[key]
                        self.symbol_columns[key] = decl.name_span[0] - (newlines[row - 1] if row else 0)
                        if kind == 'macro':
                            self.add_macro(decl.name, self.package, path, row)
            return
        calls = tuple(_calls(tags))
        starts = [call.start for call in calls]
        matching = [decl for decl in decls if decl.kind == kind]
        for decl in matching:
            props_path, row, item = properties.get((kind, decl.name), ("", 0, {}))
            if self.enabled(item, props_path):
                lo = bisect_left(starts, decl.body_start)
                hi = bisect_left(starts, decl.body_end)
                self.add(kind, decl.name, path, row=bisect_right(newlines, decl.start), props=(props_path, row),
                         columns=_columns(item), calls=calls[lo:hi], metadata=(item,))
        if not matching:
            name = Path(path).stem
            props_path, row, item = properties.get((kind, name), ("", 0, {}))
            if _resource_name(name) and self.enabled(item, props_path):
                self.add(kind, name, path, props=(props_path, row), columns=_columns(item), calls=calls, metadata=(item,))

    def add_macro(self, name: str, package: str, path: str = "", row: int = 0) -> None:
        if len(self.macros) < _MAX_RESOURCES:
            self.macros.setdefault((package, name), DbtMacro(name, package, path, row))
        else:
            self.warn("dbt macro limit exceeded; some macros were omitted.")

    def artifact_test(self, item: DbtResource, node: dict, ids: Mapping[str, str]) -> None:
        if item.kind not in {'test', 'unit_test'}:
            return
        metadata = node.get('test_metadata')
        if item.kind == 'unit_test':
            self.tests[item.key] = DbtTest(item.key, 'unit')
            model = node.get('model')
            self.test_targets[item.key] = tuple(
                ids[uid] for uid in node.get('depends_on', {}).get('nodes', [])
                if isinstance(uid, str) and uid in ids and self.resources[ids[uid]].kind == 'model'
                and self.resources[ids[uid]].package == item.package and self.resources[ids[uid]].name == model)
        elif isinstance(metadata, dict):
            name, namespace = metadata.get('name'), metadata.get('namespace')
            typ = name if _resource_name(name) else 'generic'
            if _resource_name(namespace):
                typ = namespace + '.' + typ
            kwargs = metadata.get('kwargs')
            kwargs = kwargs if isinstance(kwargs, dict) else {}
            column = node.get('column_name', kwargs.get('column_name', ''))
            self.tests[item.key] = DbtTest(item.key, typ, column if _resource_name(column) else '')
            attached = node.get('attached_node')
            if isinstance(attached, str) and attached in ids:
                self.test_targets[item.key] = (ids[attached],)
            else:
                # Only the declared model argument identifies ownership; relationship targets do not.
                model = kwargs.get('model')
                if isinstance(model, str) and len(model) <= 8192:
                    calls = template_calls(model if _OPEN.search(model) else '{{ ' + model + ' }}')
                else:
                    calls = ()
                self.test_inputs[item.key] = tuple((call.kind, call.args,
                                                   _version(next(iter(call.kwargs.values()))) if call.kwargs else '')
                                                  for call in calls if not call.dynamic)
        else:
            self.tests[item.key] = DbtTest(item.key, 'singular')

    def artifact_metadata(self, node: dict, relation: str = '') -> tuple[str, str, str]:
        parts = relation_parts(relation, dialect=self.dialect) if relation else ()
        schema = node.get('schema')
        database = node.get('database')
        materialized = node.get('config', {}).get('materialized')
        return (schema if _resource_name(schema) else parts[-2] if parts and len(parts) >= 2 else '',
                database if _resource_name(database) else parts[-3] if parts and len(parts) >= 3 else '',
                materialized if isinstance(materialized, str) and _IDENTIFIER.fullmatch(materialized) else '')

    def artifact(self, settings: DbtTargetSettings | None) -> dict[str, tuple[str, ...]]:
        if not self.package:
            return {}
        target = directory = None
        try:
            if settings is not None:
                target = settings.resolve(self.project.root, self.config, for_artifacts=True)
            directory = _artifact_directory(self.config, target)
            value = _load_manifest(directory, self.project._path, self.package, target)
            self.artifact_target = target  # Optional metadata; authored sources do not require a local profile.
            if not value:
                return {}
            manifest_project = value.get("metadata", {}).get("project_name")
        except (DbtError, OSError, ValueError, RecursionError) as exc:
            hint = f" {target.compile_hint(directory)}" if target and directory is not None else ""
            self.warn(f"Artifact ignored: {str(exc)[:350]}{hint}")
            return {}

        live: dict[tuple[str, str, str, str, str], list[str]] = defaultdict(list)
        for item in self.resources.values():
            live[_identity(item)].append(item.key)
        ids = {}
        external = []
        local_metadata = []
        malformed = False
        collections = {'nodes': _NODE_KINDS, 'sources': {'source'}, 'exposures': {'exposure'},
                       'metrics': {'metric'}, 'semantic_models': {'semantic_model'}, 'unit_tests': {'unit_test'}}
        for group, permitted in collections.items():
            entries = value.get(group, {})
            if not isinstance(entries, dict):
                malformed = True
                continue
            for uid, node in entries.items():
                if not isinstance(node, dict):
                    malformed = True
                    continue
                kind = node.get('resource_type', next(iter(permitted)) if len(permitted) == 1 else '')
                if not isinstance(kind, str) or kind not in permitted:
                    continue
                package, name = node.get("package_name"), node.get("name")
                raw_source = node.get("source_name") if kind == "source" else ""
                node_version = _version(node.get("version")) if kind == "model" else ""
                latest = _version(node.get("latest_version")) if node_version else ""
                if (not isinstance(package, str) or not _IDENTIFIER.fullmatch(package) or not _resource_name(name) or
                        kind == "source" and not _resource_name(raw_source) or
                        kind == "model" and node.get("version") is not None and not node_version):
                    malformed = True
                    continue
                source = raw_source if _resource_name(raw_source) else ""
                qualified = f"{kind}.{package}." + (source + "." if source else "") + name
                if node_version:
                    qualified += f".v{node_version}"
                # dbt's tests include a digest in their IDs, unlike relation nodes.
                if kind == 'unit_test' and _resource_name(node.get('model')):
                    qualified = f"unit_test.{package}.{node['model']}.{name}"
                if node.get('unique_id', uid) != uid or not (uid == qualified or kind == 'test' and uid.startswith(qualified + '.')):
                    malformed = True
                    continue
                config = node.get("config", {})
                if not isinstance(config, dict):
                    malformed = True
                    continue
                if config.get("enabled") is False:
                    continue
                if package == self.package:
                    matching = live.get((kind, package, source, name, node_version), ())
                    if len(matching) == 1:
                        ids[uid] = matching[0]
                        local_metadata.append((matching[0], node))
                    continue  # Never reintroduce deleted/renamed local resources or stale edges.
                if len(self.resources) + len(external) >= _MAX_RESOURCES:
                    self.warn("dbt resource limit exceeded; some artifact nodes were omitted.")
                    continue
                relation = _artifact_relation(node, config, self.dialect)
                schema, database, materialized = self.artifact_metadata(node, relation)
                origin = node.get('original_file_path')
                layer = _metadata_layer(node) or _resource_layer(kind, name, origin if isinstance(origin, str) else '')
                item = DbtResource(uid, kind, name, package=package, version=node_version, source=source,
                                   columns=_columns(node), relation=relation, latest_version=latest,
                                   layer=layer, schema=schema, database=database, artifact_materialized=materialized)
                external.append((item, node))

        # Older/minimal artifacts may not name the root project. Only accept them
        # when a node independently matches the live local project namespace.
        if manifest_project is None and not ids:
            self.warn("Artifact ignored: manifest.json has no matching local project metadata.")
            return {}
        for key, node in local_metadata:
            item = self.resources[key]
            config = node.get('config')
            config = config if isinstance(config, dict) else {}
            art_relation = _artifact_relation(node, config, self.dialect)
            art_revision = _artifact_revision(node)
            raw_relation = node.get('relation_name')
            schema, database, materialized = self.artifact_metadata(
                node, art_relation or (raw_relation if _resource_name(raw_relation) else ''))
            self.resources[key] = replace(
                item,
                layer=self.explicit_layers.get(key) or _metadata_layer(node) or item.layer,
                schema=item.schema or schema,
                database=item.database or database,
                artifact_relation=art_relation,
                artifact_revision=art_revision,
                artifact_materialized=materialized,
            )
        for item, node in external:
            self.resources[item.key] = item
            ids[item.key] = item.key
            if item.kind == 'exposure':
                self.exposures[item.key] = _extract_exposure(item.key, node, path='', row=0, package=item.package)
        edges = {}
        total_edges = 0
        for item, node in external:
            depends = node.get('depends_on')
            if depends is None:
                continue
            if not isinstance(depends, dict) or not isinstance(depends.get("nodes", []), list):
                malformed = True
                continue
            targets = {}
            for uid in depends.get("nodes", []):
                if isinstance(uid, str) and uid in ids and ids[uid] not in targets:
                    if total_edges >= _MAX_EDGES:
                        self.warn("dbt dependency edge limit exceeded; some artifact edges were omitted.")
                        break
                    targets[ids[uid]] = None
                    total_edges += 1
            if targets:
                edges[item.key] = tuple(targets)
            self.artifact_test(item, node, ids)

        macros = value.get("macros", {})
        if isinstance(macros, dict):
            for uid, entry in macros.items():
                if not isinstance(entry, dict):
                    malformed = True
                    continue
                package, name = entry.get("package_name"), entry.get("name")
                if (not isinstance(package, str) or not _IDENTIFIER.fullmatch(package) or not isinstance(name, str)
                        or not _IDENTIFIER.fullmatch(name) or uid != f"macro.{package}.{name}"
                        or entry.get("unique_id", uid) != uid or entry.get("resource_type", "macro") != "macro"):
                    malformed = True
                    continue
                if package != self.package:
                    self.add_macro(name, package)
        else:
            malformed = True
        if malformed:
            self.warn("Some invalid dbt manifest entries were ignored.")
        return edges
