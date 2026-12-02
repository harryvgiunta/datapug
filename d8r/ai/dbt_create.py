"""Limit automatic dbt file creation to a direct request in the current user message."""
from __future__ import annotations

import re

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
    """None: no automatic write; empty: the user requested a model but left the name open."""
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
