"""Authorize and decode bounded new-model proposals without publishing files."""
from __future__ import annotations

import json
import re
from itertools import chain

from datapug.dbt import DbtError, _relative
from datapug.dbt_create import _MODEL_NAME
from datapug.dbt_index import _tags
from datapug.sql import SqlError, lex_sql

_FENCES = re.compile(r"^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*\1[ \t]*\r?$|\Z)", re.MULTILINE | re.DOTALL)
_INLINE = re.compile(r"`[^`\n]*`|^[ \t]*>[^\n]*|“[^”]*”|‘[^’]*’", re.MULTILINE)
_NEGATIVE = re.compile(
    r"\b(?:don['’]?t|do not|never|not to|without|before)\s+(?:actually\s+)?"
    r"(?:creat\w*|mak\w*|sav\w*|writ\w*|persist\w*|add\w*|chang\w*|touch\w*|put\w*|plac\w*|nam\w*|call\w*)\b"
    r"|\b(?:not\s+(?:under|at|in)|(?:do not|don['’]?t|never)\s+use|instead of|avoid)[ \t]+(?:\x00|[^\s,;]+\.sql\b)"
    r"|\b(?:preview|example|draft|proposal|in chat)\s+only\b|\b(?:only|just)\s+(?:show|preview|propose)\b"
    r"|\b(?:no (?:new )?files?|dry[- ]run|not yet|show me how|how (?:to|do|can|would|could))\b"
    r"|^\s*(?:explain|preview|illustrate|suppose|imagine|propose|what if|can you explain)\b", re.IGNORECASE | re.MULTILINE)
_EXAMPLE = re.compile(r"\b(?:examples?\s*:|for example\b|e\.g\.)", re.I)
# Keeping the existing page is compatible with (and often the reason for) requesting a new file.
_KEEP_PAGE = re.compile(
    r"\b(?:without|instead of|do not|don['’]?t)\s+(?:chang\w*|edit\w*|rewrit\w*|replac\w*|modif\w*|touch\w*|overwrit\w*)"
    r"\s+(?:(?:the|this|that|my|our|original|existing|open|attached|active|current|query)\s+)*(?:query|page|file|model)\b", re.I)
# A layer of models is a creation target; a models/ path or a models directory is not.
_MODEL = (r"(?:(?:(?:a|the|first|next|new)\s+)*layer(?:\s+[0-9]+)?\s+of\s+)?"
          r"(?:(?:a|an|one|the|new|separate|another|dbt|sql|staging|intermediate|incremental|mart)\s+)*"
          r"(?:model\b|models(?=$|[.,;:!?](?=\s|$)|\s+(?:to|for|from|using|named|called|at|under|in)\b))")
_DIRECTIVE = re.compile(
    r"(?:^|[.!?;]\s+|\b(?:and(?: then)?|then)\s+|\b(?:based on|given|using|from)\s+[^,;.!?\n]{1,160},\s*)[ \t]*"
    r"(?:(?:ok(?:ay)?|great|thanks|yes|now|next|also|actually|instead|please|let['’]?s|(?:can|could|would|will) (?:you|we)|"
    r"i (?:want|need)(?: you)? to|i(?: would|['’]d) like(?: you)? to)[\s,]+)*"
    r"(?:(?:use|take)\s+(?:(?:this|that|the|my|sample|previous)\s+)*(?:query|sql)(?:\s+above)?\s+to\s+)?"
    r"(?:(?:create|make|generate|write|add|save)\s+(?:(?:me|us)\s+)?" + _MODEL +
    r"|(?:i|we)\s+(?:need|want|would like)\s+(?:a |another )?new\s+" + _MODEL +
    r"|build\s+(?:(?:me|us)\s+)?(?:a|an|new)\s+" + _MODEL +
    r"|(?:save|write)\s+(?:this|that|it)(?:\s+(?:sql|query|draft|page))?\s+as\s+" + _MODEL +
    r"|(?:turn|convert|make|save|write|put)\s+(?:this|that|it|the)(?:\s+(?:sql|query|draft|result|page))?"
    r"\s+(?:into|to|as|in)\s+(?:a\s+)?new\s+" + _MODEL + r")", re.IGNORECASE | re.MULTILINE)
_SUFFIX = re.compile(r"[ \t]+(?:file[ \t]+)?(?:(named|called|at|under|in)(?=\s|$)[ \t]*)?", re.I)
_PLACEMENT = re.compile(
    r"(?:^|[.!?;,][ \t]+|\b(?:and(?: then)?|then)[ \t]+)[ \t]*(?:please[ \t]+)?"
    r"(?:put|place|save|write)[ \t]+(?:it|(?:the|this)[ \t]+(?:new[ \t]+)?model)"
    r"[ \t]+(?:under|in|at|as|to)\b[ \t]*", re.I | re.M)
_OPERAND = re.compile(r'''(?:`([^`\r\n]+)`|"([^"\r\n]+)"|'([^'\r\n]+)'|([^\s,;!?'"`]+))(?=\s|[,;.!?]|$)''')
_SQL_MODEL_BODY = re.compile(r"\s+(?:if\s+not\s+exists\s+)?[\w.\x00]+\s+(?:as\s*(?:select\b|with\b|\()|options\s*\()", re.I)


def _path_operand(prose: str, start: int, *, required: bool, filename: bool = False) -> str | None:
    operand = _OPERAND.match(prose, start)
    if not operand:
        return None if required else ""
    quoted = operand[4] is None
    value = next(group for group in operand.groups() if group is not None)
    if not quoted:
        value = value.removesuffix(".")  # A sentence stop is not part of an unquoted filename.
    looks_like_file = any(char in value for char in "/\\.")
    if not required and not quoted and not looks_like_file:
        return ""
    try:
        path = _relative(value)
    except DbtError:
        return None
    suffix = path.suffix.lower()
    if ((filename and suffix != ".sql") or suffix not in {"", ".sql"} or not _MODEL_NAME.fullmatch(path.stem)
            or path.as_posix() != value or any(part.startswith(".") for part in path.parts)):
        return None
    tail = prose[operand.end():]
    if re.match(r'''[!?.,;](?!\s|$)|[ \t]+or\b|(?:[ \t]+and[ \t]+|,[ \t]*)[`"']?[^\s,;]+\.sql\b''', tail, re.I):
        return None  # Do not take a prefix of a filename or pick between alternatives.
    return value


def requested_model_destination(request: str, dialect: str, *, model_chat: bool = False) -> str | None:
    """A literal destination, delegating the name (''), or no creation authority (None)."""
    if len(request) > 128_000:
        return None
    prose = _FENCES.sub("\n", request)
    # Keep offsets into prose so only an explicit directive can consume a quoted operand.
    def hide(text: str) -> str:
        return re.sub(r"[^\n]", "\x00", text)

    try:
        parts = []
        pos = 0
        for tag in _tags(prose, strict=True):
            parts.extend((prose[pos:tag.start], hide(prose[tag.start:tag.end])))
            pos = tag.end
        parts.append(prose[pos:])
        masked = _INLINE.sub(lambda m: hide(m[0]), "".join(parts))
        masked = re.sub(r"(?i)(?<=[a-z])'(?=(?:t|d|s|re|ll|ve|m)\b)", "’", masked)
        tokens = lex_sql(masked, dialect=dialect)
    except (DbtError, SqlError):
        return None
    masked = "".join(hide(t.text) if t.kind in {"comment", "string", "dollar_string", "quoted_identifier"}
                     else t.text for t in tokens)
    # An example can supply input SQL, but is not a directive or a destination.
    end = example.start() if (example := _EXAMPLE.search(masked)) else len(masked)
    directives = _DIRECTIVE.finditer(masked, 0, end)
    if _NEGATIVE.search(_KEEP_PAGE.sub("", masked)):
        return None
    if not (first := next(directives, None)):
        return "" if model_chat else None
    destinations = set()
    for directive in chain((first,), directives):
        if re.search(r"\bcreate\s+model$", directive[0], re.I) and _SQL_MODEL_BODY.match(masked, directive.end()):
            return None  # SQL CREATE MODEL ... AS SELECT is not a request to write a dbt file.
        if suffix := _SUFFIX.match(prose, directive.end()):
            required = bool(suffix[1] and suffix[1].lower() != "in")
            destinations.add(_path_operand(prose, suffix.end(), required=required,
                                           filename=(suffix[1] or "").lower() in {"under", "in"}))
    for placement in _PLACEMENT.finditer(masked, first.end(), end):
        destinations.add(_path_operand(prose, placement.end(), required=True, filename=True))
    destinations.discard("")
    return None if None in destinations or len(destinations) > 1 else next(iter(destinations), "")


_FENCE_LINE = re.compile(r"^[ \t]*(`{3,}|~{3,})([^\r\n]*)\r?(?:\n|$)", re.M)


def _unique_fields(pairs: list[tuple]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise DbtError("Duplicate fields in new model metadata.")
    return fields


def creation_blocks(answer: str) -> tuple[dict, str | None, str | None]:
    """Do not silently discard an incomplete, conflicting, or unrecognized file in a bundle."""
    if len(answer) > 160_000:
        raise DbtError("The new model response exceeds the text limit.")
    blocks = {}
    markers = iter(_FENCE_LINE.finditer(answer))
    for opening in markers:
        language = opening[2].strip().lower()
        if language == "yml":
            language = "yaml"
        if language not in {"sql", "yaml", "json"} or language in blocks:
            raise DbtError("Use at most one complete sql, yaml and json fence for a new model.")
        close = next(markers, None)
        if close is None or close[1] != opening[1] or close[2].strip():
            raise DbtError("The new model proposal has incomplete fences.")
        if close.start() - opening.end() > (4096 if language == "json" else 64_000):
            raise DbtError("A new model proposal block exceeds its text limit.")
        blocks[language] = answer[opening.end():close.start()]
    fields = {}
    if "json" in blocks:
        try:
            fields = json.loads(blocks["json"], object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError) as exc:
            raise DbtError("Malformed new model metadata.") from exc
        # A direct, named creation may arrive in the ordinary document/model-edit format.
        if fields == {"kind": "document"} or (isinstance(fields, dict) and set(fields) == {"kind", "edit_model"}
                                              and fields["kind"] == "dbt" and fields["edit_model"] is True):
            fields = {"kind": "dbt"}
        if (not isinstance(fields, dict) or fields.get("kind") != "dbt"
                or fields.keys() - {"kind", "create_model", "yaml_path"}
                or any(not isinstance(v, str) or not v.strip() or len(v) > 1024 for v in fields.values())
                or "yaml_path" in fields and "yaml" not in blocks):
            raise DbtError("New model metadata accepts kind=dbt and optional create_model and yaml_path strings.")
    return fields, blocks.get("sql"), blocks.get("yaml")


def fence_echo(staged: str, fenced: str) -> bool:
    # The closing fence requires a newline even when the tool supplied a file without one.
    staged, fenced = (text.replace("\r\n", "\n") for text in (staged, fenced))
    return staged == fenced or not staged.endswith("\n") and staged + "\n" == fenced
