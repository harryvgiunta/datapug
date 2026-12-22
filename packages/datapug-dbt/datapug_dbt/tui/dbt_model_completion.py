"""In-memory completion for dbt Jinja in the SQL editor."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from heapq import nsmallest

from datapug.completion.context import _MAX_CHARS, _scan, analyze
from datapug.completion.engine import _alias, _following, _identifier
from datapug.completion.matching import name_match
from datapug.completion.models import Call, Completion, Context, Suggestion
from datapug_dbt.dbt_index import (
    DbtIndex, DbtResource, _OPEN_TO_CLOSE, _REF_KINDS, _Tag, _Token, _calls, _string, _tags,
)
from datapug.sql import SchemaContext, relation_parts
from .dbt_completion import _capture_start, _join_paths, _shadow, _template_allows_tail
from .dbt_join_completion import alias_end, quote_literal

_LIMIT = 100
_BARE_NAME = re.compile(r"[\w.-]+\Z")
_NAME_TAIL = re.compile(r"(?:[\w.]|-(?![-}]))*")
_SPACE = re.compile(r"\s*")
_VERSION_KEY = re.compile(r"\s*(?:version|v)\s*=")
_BRACES = re.compile(r"\s*[-+]?\}{1,2}")
_MACRO = re.compile(r"(?:[A-Za-z_]\w*\.)?(?:[A-Za-z_]\w*)?\Z")
_MASK = re.compile(r"[^\r\n]")
_COMMON = ("config", "doc", "env_var", "is_incremental", "log", "ref", "return", "run_query", "source", "var")


def _match_end(pattern: re.Pattern[str], text: str, start: int, end: int | None = None) -> int:
    match = pattern.match(text, start) if end is None else pattern.match(text, start, end)
    assert match is not None
    return match.end()


def _active(document: str, offset: int, dialect: str) -> _Tag | None:
    chunks, previous = [], 0
    captures = []
    for tag in _tags(document):
        if tag.start >= offset:
            break
        if offset < tag.end or offset == tag.end and not tag.closed:
            if captures:
                return None  # Captured text isn't emitted SQL or an editable relation call.
            if offset < tag.body_start and tag.kind != "raw":
                return None
            chunks.append(document[previous:tag.start])
            # SQL lexers can consume Jinja syntax as a literal. Check the host
            # position at the opener, not the SQL token at the caret inside it.
            host = "".join(chunks) + "{"
            tokens = _scan(host, dialect)
            if not tokens or tokens[-1].kind != "symbol" or tokens[-1].start != len(host) - 1:
                return None
            return tag
        if opening := _capture_start(tag):
            captures.append(opening)
        elif captures and tag.kind == '%' and tag.tokens and tag.tokens[0].text == 'end' + captures[-1]:
            captures.pop()
        chunks.append(document[previous:tag.start])
        if tag.kind == "raw":
            chunks.append(_MASK.sub(" ", document[tag.start:tag.body_start]))
            chunks.append(document[tag.body_start:tag.body_end])
            chunks.append(_MASK.sub(" ", document[tag.body_end:tag.end]))
        else:
            chunks.append(_MASK.sub(" ", document[tag.start:tag.end]))
        previous = tag.end
    return None


@dataclass(frozen=True, slots=True)
class _Arguments:
    name: str
    start: int
    index: int
    spans: tuple[tuple[int, int], ...]
    closing: bool


def _arguments(tag: _Tag, document: str, offset: int) -> _Arguments | None:
    tokens = tag.tokens
    stack: list[int] = []
    for i, token in enumerate(tokens):
        if token.end > offset:
            break
        if token.text in _OPEN_TO_CLOSE:
            stack.append(i)
        elif stack and token.text == _OPEN_TO_CLOSE[tokens[stack[-1]].text]:
            stack.pop()
    if not stack:
        return None
    i = stack[-1]
    if not i or tokens[i].text != "(" or tokens[i - 1].text not in {"ref", "source", "var", "doc"}:
        return None
    start = tokens[i - 1].start
    if tokens[i - 1].text in {"var", "doc"} and i >= 2 and (tokens[i - 2].text in {".", "|", "is"}
            or i >= 3 and tokens[i - 2].text == "not" and tokens[i - 3].text == "is"):
        return None  # Attribute, filter and test names are not calls to dbt's var.
    if i >= 2 and tokens[i - 2].text == ".":
        if i < 3 or tokens[i - 3].text != "builtins" or i >= 4 and tokens[i - 4].text == ".":
            return None
        start = tokens[i - 3].start
    if i == 2 and tag.kind == "%" and tokens[0].text in {"macro", "test"}:
        return None
    spans, left, end, closing = [], tokens[i].end, tag.body_end, False
    brackets = []
    for token in tokens[i + 1:]:
        if token.text in _OPEN_TO_CLOSE:
            brackets.append(_OPEN_TO_CLOSE[token.text])
        elif brackets and token.text == brackets[-1]:
            brackets.pop()
        elif not brackets and token.text in {",", ")"}:
            spans.append((left, token.start))
            left = token.end
            if token.text == ")":
                closing = True
                break
        elif not brackets and token.text.startswith(("'", '"')) and _string(token) is None:
            # An unclosed quote can consume a pre-existing closing paren.
            # Leave that paren and any surrounding whitespace outside the edit.
            paren = document.find(")", max(token.start, offset), token.end)
            if paren >= 0 and not document[paren + 1:token.end].strip():
                end, closing = paren, True
                spans.append((left, end))
                break
    else:
        spans.append((left, end))
    for index, (lo, hi) in enumerate(spans):
        if lo <= offset <= hi:
            return _Arguments(tokens[i - 1].text, start, index, tuple(spans), closing)
    return None


def _trim(document: str, lo: int, hi: int) -> tuple[int, int]:
    while lo < hi and document[lo].isspace():
        lo += 1
    while hi > lo and document[hi - 1].isspace():
        hi -= 1
    return lo, hi


@dataclass(frozen=True, slots=True)
class _Slot:
    start: int
    end: int
    prefix: str
    quote: str = ""


def _slot(document: str, offset: int, span: tuple[int, int]) -> _Slot | None:
    lo, hi = _trim(document, *span)
    if lo == hi:
        return _Slot(offset, offset, "")
    text = document[lo:hi]
    if text[0] in "'\"":
        quote = text[0]
        match = re.match(r"(?:\\[\s\S]|[^\\" + quote + r"])*", text[1:])
        assert match is not None
        stop = 1 + match.end()
        if stop < len(text) and text[stop] == quote:
            if stop + 1 != len(text):
                return None  # Not a simple literal argument, e.g. a concatenation.
        elif stop < len(text) and text[stop:] != "\\":
            return None
        if offset < lo + 1:
            return _Slot(lo, hi, "", quote)
        prefix = text[1:max(1, min(stop, offset - lo))]
        decoded = _string(_Token(quote + prefix + quote, 0, len(prefix) + 2))
        return _Slot(lo, hi, prefix if decoded is None else decoded, quote)
    if _BARE_NAME.fullmatch(text):
        return _Slot(lo, hi, document[lo:max(lo, min(offset, hi))])
    return None


def _value(document: str, span: tuple[int, int]) -> tuple[str, _Slot] | None:
    start, end = _trim(document, *span)
    if start == end:
        return None
    slot = _slot(document, end, (start, end))
    if slot is None:
        return None
    if slot.quote:
        result = _string(_Token(document[start:end], start, end))
        return (result, slot) if result is not None else None
    return slot.prefix, slot


def _draft_arguments(tag: _Tag, document: str, offset: int, args: _Arguments) -> _Arguments:
    """An unfinished call owns the name at the caret, not the SQL after it."""
    if tag.closed and not tag.broken:
        return args
    span = args.spans[args.index]
    delimiter = "}}" if tag.kind == "{" else "%}"
    value_start = span[0]
    if args.name == "ref" and (keyword := _VERSION_KEY.match(document, value_start, offset)):
        value_start = keyword.end()
    complete = _value(document, (value_start, span[1]))
    if (complete is not None and (complete[1].quote or document.find("--", offset, complete[1].end) < 0)
            and all(document.find(mark, offset, complete[1].end) < 0 for mark in ("\n", "\r", delimiter))):
        return args  # An intact literal may contain spaces or punctuation; replace it as a unit.

    before = (value_start, offset)
    slot = _slot(document, offset, before)
    if slot is None:
        return args
    if slot.quote and _value(document, before) is not None:
        end, closed_quote = slot.end, True
    else:
        end = _match_end(_NAME_TAIL, document, offset, tag.body_end)
        closed_quote = bool(slot.quote and document.startswith(slot.quote, end))
        end += int(closed_quote)
    next_pos = _match_end(_SPACE, document, end)
    following = document[next_pos:next_pos + 1]
    host_tail = (following in {"}", ";"} or document.startswith(("--", "/*"), next_pos)
                 or next_pos > end and following.isalpha() and not re.match(r"(?:and|or|if|in|is|not)\b", document[next_pos:]))
    if next_pos < tag.body_end and following not in {",", ")"} and not host_tail and not document.startswith(
            (delimiter, "-" + delimiter, "+" + delimiter), next_pos):
        # After a closed quote or a bare name, operators may continue a Jinja expression.
        # Inside an unfinished quote, never absorb following punctuation or host SQL.
        if closed_quote or (not slot.quote and (next_pos == end or not following.isalpha())):
            return args
    spans = (*args.spans[:args.index], (span[0], end))
    if following == ",":
        rest = args.spans[args.index + 1:] if next_pos == span[1] else ()
        spans += rest or ((next_pos + 1, tag.body_end),)
    return _Arguments(args.name, args.start, args.index, spans, following == ")")


def _matching(prefix: str, names: Iterable[str]) -> list[str]:
    ranked = ((match, name.casefold(), name) for name in names if (match := name_match(prefix, name)) is not None)
    return [name for _, _, name in nsmallest(_LIMIT, ranked)]


def _item(slot: _Slot, name: str, detail: str, kind: str, args: _Arguments, *,
          next_slot: bool = False, version: bool = False, key: str = "") -> Suggestion:
    # Numeric versions can be bare; non-numeric ones must stay literal strings.
    quote = slot.quote or "'"
    literal = name if version and not slot.quote and re.fullmatch(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", name) else quote_literal(name, quote)
    insert = key + literal
    cursor_back = 0
    if args.index == len(args.spans) - 1:
        if next_slot:
            insert += ", "
        if not args.closing:
            insert += ")"
            cursor_back = int(next_slot)
    return Suggestion(key + name, insert, detail, kind, cursor_back=cursor_back)


def _literalize_before(item: Suggestion, document: str, slot: _Slot,
                       before: Iterable[tuple[str, _Slot]]) -> Suggestion:
    edits = [(name, value) for name, value in before if not value.quote]
    if not edits:
        return item
    parts, pos = [], edits[0][1].start
    for name, value in edits:
        parts.extend((document[pos:value.start], quote_literal(name)))
        pos = value.end
    parts.extend((document[pos:slot.start], item.insert))
    return Suggestion(item.label, "".join(parts), item.detail, item.kind, cursor_back=item.cursor_back,
                      start=edits[0][1].start, end=slot.end)


def _result(slot: _Slot, items: Iterable[Suggestion], args: _Arguments | None = None) -> Completion:
    proposals = tuple(items)[:_LIMIT]
    call = Call(args.name, args.index, args.start) if args else None
    return Completion(Context(slot.start, slot.end, token=slot.prefix, quote=slot.quote,
                              clause="jinja", blocked=not proposals, call=call, literal=bool(slot.quote)), proposals)


def _complete_source(index: DbtIndex, document: str, offset: int, args: _Arguments) -> Completion:
    slot = _slot(document, offset, args.spans[args.index])
    if slot is None or len(args.spans) > 2:
        return _result(_Slot(offset, offset, ""), (), args)
    sources = [item for item in index.resources.values() if item.kind == "source"]
    if args.index == 0:
        groups = {item.source for item in sources if index.resolve("source", (item.source, item.name), {}) is not None}
        choices = (_item(slot, name, "source name", "source", args, next_slot=True)
                   for name in _matching(slot.prefix, groups))
        if len(args.spans) == 2:
            # Reuse the authored comma, whitespace and opening quote. The next key edits the table slot.
            end = _match_end(_SPACE, document, args.spans[1][0])
            end += int(document[end:end + 1] in {"'", '"'})
            choices = (replace(item, insert=item.insert + document[slot.end:end], end=end) for item in choices)
        return _result(slot, choices, args)
    if args.index == 1 and args.spans and (first := _value(document, args.spans[0])):
        group = first[0]
        names = {item.name for item in sources if item.source == group and index.resolve("source", (group, item.name), {})}
        return _result(slot, (_literalize_before(_item(slot, name, group, "source", args), document, slot, (first,))
                              for name in _matching(slot.prefix, names)), args)
    return _result(slot, (), args)


def _versions(index: DbtIndex, refs: list[DbtResource], names: tuple[str, ...]) -> set[str]:
    return {item.version for item in refs if item.version and item.name == names[-1] and
            (resolved := index.resolve("ref", names, {"v": item.version})) is not None and resolved.key == item.key}


def _version_suffix(document: str, spans: tuple[tuple[int, int], ...]) -> tuple[bool, dict]:
    if spans:
        lo, hi = spans[0]
        keyword = _VERSION_KEY.match(document, lo, hi)
        if keyword:
            existing = _value(document, (keyword.end(), hi))
            return True, {"v": existing[0]} if existing else {}
    return False, {}


def _complete_ref(index: DbtIndex, document: str, offset: int, args: _Arguments) -> Completion:
    refs = [item for item in index.resources.values() if item.kind in _REF_KINDS]
    lo, hi = args.spans[args.index]
    keyword = _VERSION_KEY.match(document, lo, hi)
    if keyword and offset >= keyword.end() and args.index in {1, 2} and len(args.spans) == args.index + 1:
        slot = _slot(document, offset, (keyword.end(), hi))
        raw_before = tuple(_value(document, span) for span in args.spans[:args.index])
        before = tuple(value for value in raw_before if value is not None)
        if slot is not None and len(before) == len(raw_before):
            versions = _versions(index, refs, tuple(value[0] for value in before))
            return _result(slot, (_literalize_before(_item(slot, version, "model version", "version", args, version=True),
                                                    document, slot, before)
                                  for version in _matching(slot.prefix, versions)), args)
    slot = _slot(document, offset, (lo, hi))
    if slot is None or len(args.spans) > 3:
        return _result(_Slot(offset, offset, ""), (), args)
    options = []
    if args.index == 0:
        version_keyword, kwargs = _version_suffix(document, args.spans[1:])
        if not version_keyword:
            model = _value(document, args.spans[1]) if len(args.spans) > 1 else None
            known_model = model[0] if model is not None and any(item.name == model[0] for item in refs) else None
            _, package_kwargs = _version_suffix(document, args.spans[2:])
            packages = {item.package for item in refs if item.package and
                        (known_model is None or index.resolve("ref", (item.package, known_model), package_kwargs) is not None)}
            options.extend(_item(slot, package, "dbt package", "package", args, next_slot=True)
                           for package in _matching(slot.prefix, packages))
        if len(args.spans) == 1 or version_keyword and len(args.spans) == 2:
            targets = {name: target for name in {item.name for item in refs}
                       if (target := index.resolve("ref", (name,), kwargs)) is not None}
            for name in _matching(slot.prefix, targets):
                item = targets[name]
                options.append(_item(slot, name, item.label, item.kind, args))
    elif args.index == 1 and args.spans and (first := _value(document, args.spans[0])) is not None:
        package = first[0]
        has_version, kwargs = _version_suffix(document, args.spans[2:])
        if len(args.spans) == 2 or has_version:
            names = {item.name for item in refs if item.package == package}
            targets = {name: target for name in names
                       if (target := index.resolve("ref", (package, name), kwargs)) is not None}
            for name in _matching(slot.prefix, targets):
                item = targets[name]
                options.append(_literalize_before(_item(slot, name, item.label, item.kind, args), document, slot, (first,)))
    if args.index in {1, 2} and len(args.spans) == args.index + 1 and not slot.quote and "version".startswith(slot.prefix):
        raw_before = tuple(_value(document, span) for span in args.spans[:args.index])
        before = tuple(value for value in raw_before if value is not None)
        if len(before) == len(raw_before):
            versions = _versions(index, refs, tuple(value[0] for value in before))
            options.extend(_literalize_before(_item(slot, version, "model version", "version", args, version=True,
                                                    key="version="), document, slot, before)
                           for version in _matching("", versions))
    # Merge the individually bounded model/package/version lists by match strength first.
    options.sort(key=lambda item: (name_match(slot.prefix, item.label), item.kind == "package", item.label.casefold(), item.label))
    return _result(slot, options, args)


def _relation_alias_edit(document: str, start: int, end: int, index: DbtIndex) -> tuple[int, str, Context | None]:
    """Find the authored alias or the insertion point for one in this SQL scope."""
    dialect = index.dialect
    marker = "_dbt_active_relation_"
    folded = document.casefold()
    while marker in folded:
        marker += marker
    host = document[:start] + " " + marker + " " + document[end:]

    def bind(tag: _Tag) -> str:
        if tag.tokens and tag.tokens[0].text == "config":
            return ""
        for call in _calls((tag,)):
            if call.standalone and not call.dynamic:
                target = index.resolve(call.kind, call.args, call.kwargs)
                physical = relation_parts(target.relation, dialect=dialect) if target and target.relation else ()
                name = _identifier(physical[-1] if physical else call.args[-1], dialect)
                if any(len(line) >= len(name) for line in host[tag.start:tag.end].splitlines()):
                    return name
        return "_"  # Unknown template sources still provide their explicit aliases.

    context = None
    reference = None
    identifiers = set()
    for path in _join_paths(host, start) if '{%' in host else (host,):
        shadow = _shadow(path, dialect, bind=bind)
        if shadow is None:
            return end, '', None
        context = analyze(shadow[0], start + 1, SchemaContext(), dialect=dialect)
        if context.blocked or context.clause not in {'from', 'join'} or context.call or context.qualifier:
            return end, '', None
        relation = next((r for r in context.relations if r.name == marker and not r.outer), None)
        if relation is None or reference is not None and relation.reference != reference:
            return end, '', None
        reference = relation.reference
        identifiers.update(context.identifiers)
    if context is None:
        return end, '', None
    suffix = _following(document, end)
    if not _template_allows_tail(suffix, predicate=False):
        return end, "", None
    if suffix.startswith((".", "(")):
        return end, "", None
    explicit_as = re.match(r"AS\b", suffix, re.I)
    if explicit_as:
        as_end = len(document) - len(suffix) + explicit_as.end()
        suffix = _following(document, as_end)
        if not _template_allows_tail(suffix, predicate=False):
            return end, "", None
        end = as_end
    if reference != marker and reference is not None and suffix.startswith(reference):
        return alias_end(document, len(document) - len(suffix) + len(reference), dialect), '', None
    context = replace(context, identifiers=tuple(identifiers))
    if explicit_as and document[end:] and document[end:].isspace():
        return len(document), "", context
    return end, " " if explicit_as else " AS ", context


@dataclass(frozen=True, slots=True)
class _RelationTail:
    end: int
    text: str
    scope: Context | None
    separator: str

    def finish(self, item: Suggestion, call: str, name: str, dialect: str) -> Suggestion:
        alias = _identifier(_alias(name, self.scope), dialect) if self.scope is not None else ""
        return replace(item, insert=call + self.text + alias + self.separator,
                       end=self.end, cursor_back=len(self.separator))


def _expression_tail(document: str, tag: _Tag, call_end: int) -> tuple[int, str] | None:
    braces = _BRACES.match(document, call_end)
    if braces:
        tag_end = braces.end()
        delimiter = braces.group()
        if not delimiter.endswith("}}"):
            delimiter = (" " if delimiter == "}" else "") + delimiter + "}"
    else:
        suffix = document[_match_end(_SPACE, document, call_end):]
        compound = (suffix.startswith(("(", ".", "[", "|", "~", "+", "-", "*", "/", "%", "=", "!=", "<", ">"))
                    and not suffix.startswith(("/*", "--")) or re.match(r"(?:if|else|and|or|in|is|not)\b", suffix))
        if tag.closed and not tag.broken or compound:
            return None  # A filter, attribute, or compound expression follows this call.
        tag_end, delimiter = call_end, " }}"
        if not suffix and document[call_end:] and not re.search(r"[\r\n]", document[call_end:]):
            tag_end, delimiter = len(document), document[call_end:] + "}}"
    return tag_end, delimiter


def _relation_tail(document: str, tag: _Tag, call_end: int, index: DbtIndex) -> _RelationTail | None:
    tail = _expression_tail(document, tag, call_end)
    if tail is None:
        return None
    tag_end, delimiter = tail
    end, alias_prefix, scope = _relation_alias_edit(document, tag.start, tag_end, index)
    if end > tag_end and document[tag_end] not in " \t\r\n/-":
        delimiter += " "  # An existing alias or AS was flush against the braces.
    separator = " " if scope is not None and end < len(document) and (document[end].isalnum() or document[end] == "_") else ""
    return _RelationTail(end, delimiter + document[tag_end:end] + alias_prefix, scope, separator)


def _finish_relation(result: Completion, document: str, tag: _Tag, args: _Arguments, index: DbtIndex) -> Completion:
    if (not result.items or tag.kind != "{" or tag.tokens[0].start != args.start
            or args.name == "source" and args.index == 0):
        return result  # A partial source, nested call or statement doesn't own the expression tail.
    last = len(args.spans) - 1
    version, kwargs = _version_suffix(document, args.spans[-1:]) if args.name == "ref" else (False, {})
    if args.index < last and version and not kwargs:
        return result
    value_end = _trim(document, *args.spans[-1])[1] if args.index < last else result.context.end
    call_end = value_end
    if args.closing:
        close = _match_end(_SPACE, document, call_end)
        if not document.startswith(")", close):
            return result
        call_end = close + 1
    tail = _relation_tail(document, tag, call_end, index)
    if tail is None:
        return result
    items = []
    for item in result.items:
        name = item.label
        if item.kind == "package":
            model = _value(document, args.spans[1]) if last >= 1 else None
            if not model or not model[1].quote or not index.resolve("ref", (name, model[0]), kwargs):
                items.append(item)
                continue
            name = model[0]
        elif item.kind == "version":
            previous = _value(document, args.spans[args.index - 1])
            assert previous is not None
            name = previous[0]
        insert = item.insert + document[result.context.end:value_end]
        if args.closing:
            insert += document[value_end:call_end]
        elif args.index < last:
            insert += ")"  # Last-slot proposals already include the missing parenthesis.
        items.append(tail.finish(item, insert, name, index.dialect))
    return replace(result, items=tuple(items))


def _after_call(index: DbtIndex, document: str, offset: int, tag: _Tag) -> Completion | None:
    """After the closing parenthesis, finish only an already resolved, literal relation call."""
    if tag.kind != "{" or not tag.tokens or tag.tokens[0].text not in {"ref", "source", "builtins"}:
        return None
    call = next(_calls((tag,)), None)
    if (call is None or call.dynamic or call.start != tag.tokens[0].start or call.end > offset
            or not re.fullmatch(r"\s*(?:[-+]?\}?)", document[call.end:offset])):
        return None
    resource = index.resolve(call.kind, call.args, call.kwargs)
    if resource is None or (tail := _relation_tail(document, tag, call.end, index)) is None:
        return None
    item = tail.finish(Suggestion(resource.name, "", resource.label, resource.kind), "", resource.name, index.dialect)
    return _result(_Slot(call.end, tail.end, ""), (item,))


def _complete_var(index: DbtIndex, document: str, offset: int, tag: _Tag, args: _Arguments,
                  *, opening: str = "") -> Completion:
    slot = _slot(document, offset, args.spans[args.index]) if args.index == 0 else None
    if slot is None:
        return _result(_Slot(offset, offset, ""), (), args)
    # A default is its own expression: leave the comma and everything after it alone.
    end, after = slot.end, ""
    if len(args.spans) == 1:
        after = "" if args.closing else ")"
        if tag.kind == "{" and tag.tokens[0].start == args.start:
            call_end = end
            if args.closing:
                call_end = _match_end(_SPACE, document, end) + 1
            if tail := _expression_tail(document, tag, call_end):
                end, delimiter = tail
                after += document[slot.end:call_end] + delimiter
    items = (Suggestion(name, opening + quote_literal(name, slot.quote or "'") + after,
                        index.variables[name], "variable", start=slot.start, end=end)
             for name in _matching(slot.prefix, index.variables))
    return _result(slot, items, args)


def _complete_doc(index: DbtIndex, document: str, offset: int, args: _Arguments) -> Completion:
    slot = _slot(document, offset, args.spans[args.index])
    if slot is None or len(args.spans) > 2:
        return _result(_Slot(offset, offset, ''), (), args)
    names = {name: resource.path for (kind, name), resource in index.symbols.items() if kind == 'doc' and resource}
    if len(args.spans) == 2:
        if args.index == 0:
            names = {index.package: 'local package'} if index.package and names else {}
        else:
            prefix = _value(document, args.spans[0])
            if not prefix or prefix[0] != index.package or not prefix[1].quote:
                return _result(slot, (), args)
    return _result(slot, (_item(slot, name, names[name], 'doc', args) for name in _matching(slot.prefix, names)), args)


def complete_description(index: DbtIndex | None, path: str, document: str, offset: int) -> Completion | None:
    """No SQL lexer or YAML parse while typing: use only description marks for this exact draft."""
    if index is None or path not in index.description_ranges or index.read(path) != document:
        return None
    for first, last in index.description_ranges[path]:
        if not first <= offset < last:
            continue
        segment, cursor = document[first:last], offset - first
        if len(segment) > _MAX_CHARS:
            return None
        tag = next((tag for tag in _tags(segment) if tag.kind == '{' and tag.body_start <= cursor <= tag.body_end), None)
        if tag and (args := _arguments(tag, segment, cursor)) and args.name == 'doc':
            result = _complete_doc(index, segment, cursor, _draft_arguments(tag, segment, cursor, args))
            context = result.context
            call = replace(context.call, start=context.call.start + first) if context.call else None
            return replace(result, context=replace(context, start=context.start + first, end=context.end + first, call=call))
    return None


def _complete_macro(index: DbtIndex | None, document: str, offset: int, tag: _Tag, manual: bool) -> Completion:
    left, right = offset, offset
    while left > tag.body_start and (document[left - 1].isalnum() or document[left - 1] in "_."):
        left -= 1
    while right < tag.body_end and (document[right].isalnum() or document[right] in "_."):
        right += 1
    slot = _Slot(left, right, document[left:offset])
    tokens = tag.tokens
    if any(token.text.startswith(("'", '"')) and token.start < offset and
           (offset < token.end or offset == token.end and _string(token) is None) for token in tokens):
        return _result(slot, ())
    if not _MACRO.fullmatch(document[left:right]) or not slot.prefix and not manual:
        return _result(slot, ())
    before = [token.text for token in tokens if token.end <= left]
    if tag.kind == "%" and (not before or before[0] not in {"do", "elif", "for", "if", "set"} or
                            before[0] == "for" and "in" not in before or before[0] == "set" and "=" not in before):
        return _result(slot, ())
    if before and before[-1] not in {"do", "elif", "if", "in", "not", "and", "or", "(", "[", "{", ",", "=", "+", "-", "~", ":"}:
        return _result(slot, ())
    suffix = document[right:tag.body_end].lstrip()
    tail, back = ("", 0) if suffix.startswith("(") else ("(", 0) if suffix.startswith(")") else ("()", 1)
    names: dict[str, str] = dict.fromkeys(_COMMON, "dbt function")
    names.update({"builtins.ref": "dbt builtin", "builtins.source": "dbt builtin"})
    if index is not None:
        for macro in index.macros:
            if macro.package:
                names[f"{macro.package}.{macro.name}"] = macro.package
            if macro.path:
                names[macro.name] = macro.package or "local macro"
    macros = [Suggestion(name, name + tail, names[name], "macro", cursor_back=back)
              for name in _matching(slot.prefix, names)]
    if (index is not None and tag.kind == "{" and not before and slot.prefix == "var"
            and right == offset and index.variables):
        # Keep the regular var() function first. Variable rows can instead finish the call in one edit.
        pos = _match_end(_SPACE, document, right)
        if document.startswith("(", pos):
            argument_offset = pos + 1
            args = _arguments(tag, document, argument_offset)
            if args is not None:
                args = _draft_arguments(tag, document, argument_offset, args)
                macros[1:1] = _complete_var(index, document, argument_offset, tag, args).items
        else:
            args = _Arguments("var", left, 0, ((right, right),), document.startswith(")", pos))
            macros[1:1] = _complete_var(index, document, right, tag, args, opening="(").items
    return _result(slot, macros)


def complete_dbt(index: DbtIndex | None, document: str, offset: int, manual: bool) -> Completion | None:
    """Complete dbt Jinja only; None delegates to the editor's native mode."""
    if not 0 <= offset <= len(document) or len(document) > _MAX_CHARS:
        return None
    tag = _active(document, offset, index.dialect if index is not None else "postgres")
    if tag is None:
        return None
    if tag.kind in {"#", "raw"}:
        return _result(_Slot(offset, offset, ""), ())
    args = _arguments(tag, document, offset)
    if args is not None:
        if index is None:
            return _result(_Slot(offset, offset, ""), (), args)
        args = _draft_arguments(tag, document, offset, args)
        if args.name == 'doc':
            return _complete_doc(index, document, offset, args)
        if args.name == "var":
            return _complete_var(index, document, offset, tag, args)
        result = (_complete_source(index, document, offset, args) if args.name == "source"
                  else _complete_ref(index, document, offset, args))
        return _finish_relation(result, document, tag, args, index)
    if index is not None and (finished := _after_call(index, document, offset, tag)) is not None:
        return finished
    if offset > tag.body_end:
        return _result(_Slot(offset, offset, ""), ())
    return _complete_macro(index, document, offset, tag, manual)
