"""Recognize standalone dbt move directives without mining examples or editor contents."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from datapug.dbt import DbtError


@dataclass(frozen=True)
class MoveRequest:
    source: str
    destination: str
    model_only: bool


# Quotes delimit a single literal path; only the entire user message can grant permission.
_PATH = r'''(?:`[^`\r\n]+`|"[^"\r\n]+"|'[^'\r\n]+'|[\w./-]+?)'''
_EXTENSIONS = r"(?:sql|py|ya?ml|md|csv)"
_QUOTED_DATA = re.compile(r'''^[ \t]*(`{3,}|~{3,})[^\n]*\n(?s:.*?)(?:^[ \t]*\1[ \t]*$|\Z)|^[ \t]*>[^\n]*|'''
                          r'''(?<!\w)(?:`[^`\n]*`|"[^"\n]*"|'[^'\n]*')''', re.M)
_PREFIX = r"(?:(?:please[, ]+|(?:can|could|would|will) you +|I'd like (?:you )?to +))*"
_CURRENT = r"(?:this|the (?:current|open|active)) (?:dbt )?(?:model|file)"
_SUBJECT = rf"(?:(?P<current>{_CURRENT})|(?:(?:the )?(?P<kind>(?:dbt )?(?:model|file)) +)?(?:from +)?(?P<source>{_PATH}))"
_MOVE_SOURCE = rf"{_PREFIX}(?:move|relocate) +{_SUBJECT}"
_TO = rf" +(?:into|to) +(?:(?:the )?(?:folder|directory) +)?(?P<destination>{_PATH})"
_DIRECTIVE = re.compile(_MOVE_SOURCE + _TO + r"[.!?]?", re.I)
_JOIN = r"(?:\band(?: then| also)?\b|\bthen\b|[.;!?,]|\n)"
_MOVE_CLAUSE = re.compile(rf"(?:^|{_JOIN})[ \t]*{_MOVE_SOURCE}(?=\s|[.;!?,](?:\s|$)|$)", re.I | re.M)
_CLAUSE_DEST = re.compile(_TO + rf"(?=[ \t]*(?:{_JOIN}|$))", re.I | re.M)
_STANDALONE = "Request one move on its own: Move <project-relative file> to <folder or same-name path>."


def _literal(token: str) -> str:
    return token[1:-1] if token.startswith(('`', '"', "'")) else token


def _file_operand(source: str) -> bool:
    return ('/' in source or source in {'.gitignore', '.dbtignore'}
            or bool(re.fullmatch(rf'\.{_EXTENSIONS}', PurePosixPath(source).suffix, re.I)))


def _mask_data(match: re.Match[str]) -> str:
    # Preserve the category of quoted operands without searching for directives inside them.
    token = match[0]
    if re.fullmatch(_PATH, token):
        return 'path.sql' if _file_operand(_literal(token)) else 'operand'
    return ' '


def requested_file_move(request: str, current_path: str | None) -> MoveRequest | None:
    text = request.strip()
    if len(text) > 128_000:
        return None
    match = _DIRECTIVE.fullmatch(text)
    if not match:
        prose = _QUOTED_DATA.sub(_mask_data, text)
        for clause in _MOVE_CLAUSE.finditer(prose):
            if (_CLAUSE_DEST.match(prose, clause.end()) if clause['current'] else _file_operand(clause['source'])):
                raise DbtError(_STANDALONE)
        return None
    if current := match['current']:
        if current_path is None:
            raise DbtError("Name the project-relative source file or open it before requesting a move.")
        source = current_path
    else:
        source = _literal(match['source'])
        if not _file_operand(source):
            return None  # Moving an SQL clause, for example, is not a filesystem operation.
    return MoveRequest(source, _literal(match['destination']), (current or match['kind'] or '').lower().endswith('model'))
