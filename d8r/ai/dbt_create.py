"""Authorize and decode bounded new-model proposals without publishing files."""
from __future__ import annotations

import json
import re

from d8r.dbt import DbtError
from d8r.sql import SqlError, lex_sql

_FENCES = re.compile(r"^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*\1[ \t]*\r?$|\Z)", re.MULTILINE | re.DOTALL)
_INLINE = re.compile(r"`[^`\n]*`|^[ \t]*>[^\n]*", re.MULTILINE)
_NEGATIVE = re.compile(
    r"\b(?:don['’]?t|do not|never|not to|without|before)\s+(?:actually\s+)?"
    r"(?:creat\w*|mak\w*|sav\w*|writ\w*|persist\w*|add\w*|chang\w*|touch\w*)\b"
    r"|\b(?:preview|example|draft|proposal|in chat)\s+only\b|\b(?:only|just)\s+(?:show|preview|propose)\b"
    r"|\b(?:no (?:new )?files?|dry[- ]run|not yet|for example|show me how|how (?:to|do|can|would|could))\b"
    r"|^\s*(?:explain|preview|illustrate|suppose|imagine|propose|what if|can you explain)\b", re.IGNORECASE | re.MULTILINE)
_MODEL = r"(?:(?:a|an|one|the|new|separate|another|dbt|sql|staging|intermediate|incremental|mart)\s+)*model\b"
_DIRECTIVE = re.compile(
    r"(?:^|[.!?;]\s+|\b(?:and(?: then)?|then)\s+)[ \t]*"
    r"(?:(?:please|(?:can|could|would|will) you|i (?:want|need)(?: you)? to|i(?: would|['’]d) like(?: you)? to)\s+)*"
    r"(?:(?:create|make|generate|write|add|save)\s+(?:(?:me|us)\s+)?" + _MODEL +
    r"|build\s+(?:(?:me|us)\s+)?(?:a|an|new)\s+" + _MODEL +
    r"|(?:save|write)\s+(?:this|that|it)(?:\s+(?:sql|query|draft|page))?\s+as\s+" + _MODEL +
    r"|(?:turn|convert|make|save|write|put)\s+(?:this|that|it|the)(?:\s+(?:sql|query|draft|result|page))?"
    r"\s+(?:into|to|as|in)\s+(?:a\s+)?new\s+" + _MODEL + r")", re.IGNORECASE | re.MULTILINE)
_NAMED = re.compile(r"[ \t]+(?:file[ \t]+)?(?:(?:named|called|at)[ \t]+(?:`([^`\n]+)`|\"([^\"\n]+)\"|"
                    r"'([^'\n]+)'|([^\s,;!?]+))|`([^`\n]+)`|([\w./-]+\.sql)\b)", re.IGNORECASE)


def requested_model_destination(request: str, dialect: str) -> str | None:
    """None: no new model authorized; empty: the user left the name open."""
    if len(request) > 128_000:
        return None
    prose = _FENCES.sub("\n", request)
    # Keep offsets into prose for quoted filenames, but do not authorize writes from quoted SQL or examples.
    masked = _INLINE.sub(lambda m: " " * len(m[0]), prose)
    masked = re.sub(r"(?i)(?<=[a-z])'(?=(?:t|d|s|re|ll|ve|m)\b)", "’", masked)
    try:
        tokens = lex_sql(masked, dialect=dialect)
    except SqlError:
        return None
    masked = "".join(re.sub(r"[^\n]", " ", t.text) if t.kind in {"comment", "string", "dollar_string", "quoted_identifier"}
                     else t.text for t in tokens)
    if _NEGATIVE.search(masked) or not (match := _DIRECTIVE.search(masked)):
        return None
    named = _NAMED.match(prose, match.end())
    return next(value for value in named.groups() if value).removesuffix(".") if named else ""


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
