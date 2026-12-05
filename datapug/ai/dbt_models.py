"""Model-section preferences at the chat boundary; never render Jinja or reformat authored SQL."""
from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict

from datapug.dbt import DbtError
from datapug.dbt_index import _tags
from datapug.dbt_preferences import DbtPreferences
from datapug.sql import SqlError, lex_sql

SQL_BLOCK = re.compile(r"^```sql[^\S\r\n]*\r?\n((?:(?!```)[^\r\n]*\r?\n)*)^```[^\S\r\n]*\r?$", re.M | re.I)


def model_guidance(preferences: DbtPreferences) -> str:
    return ("For generated dbt models, follow the workspace's section preferences below. "
            "With config_header off, inherit project configuration: never introduce config() or move it to YAML; "
            "leave authored config intact. With it on, inline config is permitted when relevant. "
            "With source_ctes on, gather source()/ref() inputs into named CTEs; otherwise use them directly. "
            "With transform_ctes on, separate transformations into meaningful named CTEs; otherwise preserve "
            "the query's structure. With final_cte on, use a final CTE and select its output; otherwise keep "
            "the direct output query. With section_comments on, label the sections briefly; otherwise don't "
            "add section headings. Preserve semantics and authored comments in either case. "
            "These options do not apply to native queries, tests or YAML.\nModel section preferences: "
            + json.dumps(asdict(preferences)))


def _headers(text: str, dialect: str) -> Iterator[tuple[int, int, tuple[str, ...]]]:
    """Direct config tags in the preamble only, not in SQL strings, raw blocks or comments."""
    if "config" not in text:
        return
    pos = 0
    for tag in _tags(text):
        gap = text[pos:tag.start].lstrip()
        if gap:
            if not gap.startswith(("--", "/*")):
                return
            try:
                trivia = lex_sql(gap, dialect=dialect)
            except SqlError:
                continue  # The tag can be inside a still-open SQL block comment.
            if any(token.kind not in {"whitespace", "comment"} for token in trivia):
                return
            if trivia[-1].kind == "comment" and trivia[-1].text.startswith("--"):
                continue  # The SQL line comment has not ended before this tag.
        pos = tag.end
        if tag.kind == "#" and tag.closed:
            continue
        words = tuple(token.text for token in tag.tokens)
        if tag.kind != "{" or not words or words[0] != "config":
            return
        if not tag.closed or tag.broken:
            raise DbtError("The proposed dbt model has an incomplete config header.")
        if len(words) > 1:
            if words[1] != "(" or words[-1] != ")":
                return
            depth = 0
            for word in words[1:-1]:
                depth += (word == "(") - (word == ")")
                if not depth:
                    return  # e.g. config(...) or other(): not a standalone call.
        yield tag.start, tag.end, words


_BLANK_LINES = re.compile(r"(?:[ \t]*(?:\r\n|[\r\n]))+")


def project_default_model(sql: str, document: str, request: str, dialect: str) -> str:
    """Discard generated headers, but never let this policy remove an authored configuration."""
    authored = Counter(words for _, _, words in _headers(document, dialect))
    generated = tuple(_headers(sql, dialect))
    if not generated and not authored:
        return sql
    allowed = authored.copy()
    for fragment in SQL_BLOCK.findall(request) or (request,):
        allowed |= Counter(words for _, _, words in _headers(fragment, dialect))
    retained: Counter[tuple[str, ...]] = Counter()
    parts: list[str] = []
    pos = 0
    for start, end, words in generated:
        if retained[words] < allowed[words]:
            retained[words] += 1
            continue
        line = max(sql.rfind("\n", pos, start), sql.rfind("\r", pos, start)) + 1
        if not sql[max(pos, line):start].strip():
            start = max(pos, line)
        parts.append(sql[pos:start])
        newline = _BLANK_LINES.match(sql, end)
        pos = newline.end() if newline else end
    if authored - retained:
        raise DbtError("The proposal changes an authored config header. Keep the original, or enable Model config in DBT preferences.")
    if not parts:
        return sql
    parts.append(sql[pos:])
    return "".join(parts)
