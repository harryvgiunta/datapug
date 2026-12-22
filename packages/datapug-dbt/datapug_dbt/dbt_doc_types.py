"""Shared metadata-only dbt documentation types and identifier validators."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import TypeGuard


@dataclass(frozen=True, slots=True)
class DocumentationColumn:
    name: str
    data_type: str = ''
    needs_description: bool = True


@dataclass(frozen=True, slots=True)
class DocumentationRequest:
    kind: str
    name: str
    relation: str
    columns: tuple[DocumentationColumn, ...]
    needs_description: bool = True


@dataclass(frozen=True, slots=True)
class DocumentationResult:
    description: str
    columns: tuple[tuple[str, str], ...]


_TEMPLATE = re.compile(r'\{[{%#]')
# A type declaration can contain arbitrary expressions or enum literals. Only send the
# identifier, numeric modifiers and common type qualifiers if the whole field matches.
_BARE = r'[^\W\d][\w$]*'
_IDENT = rf'(?:{_BARE}|"{_BARE}")'
_RELATION = re.compile(rf'{_IDENT}(?:\.{_IDENT})*')
_TYPE = re.compile(
    rf'{_IDENT}(?:\.{_IDENT})*(?: (?:varying|precision))?'
    r'(?:\( *\d+(?: *, *-?\d+)? *\))?(?: (?:with|without) time zone)?(?:\[\])*',
    re.I,
)


def _name(value: object, limit: int = 256) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value.isprintable()
        and bool(value.strip())
        and not _TEMPLATE.search(value)
    )


def documentation_identifier(value: object) -> bool:
    """Whether a raw identifier can be shared without including expressions or templates."""
    return _name(value) and re.fullmatch(_BARE, value) is not None


def documentation_relation(value: object) -> bool:
    """Whether a physical name is a (possibly quoted) sequence of identifiers."""
    return _name(value, 1024) and _RELATION.fullmatch(value) is not None


def documentation_type(value: object) -> str:
    """Return a literal type without expressions, defaults, comments or enum values."""
    return value if _name(value) and _TYPE.fullmatch(value) else ''
