"""Native SQL text and immutable completion metadata.

This is deliberately not a SQL parser. The database owns SQL grammar and name
resolution. Tokens preserve every byte, including trivia; their kinds are word,
quoted_identifier, string, dollar_string, number, parameter, symbol, whitespace,
and comment. Only saved relation calls and their declared parameter kinds expand.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import re
from types import MappingProxyType

_ASCII_FOLD = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')


@dataclass(frozen=True)
class FnDef:
    name: str
    params: tuple[str, ...] = ()
    body: str = ""
    doc: str = ""
    param_types: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", tuple(self.params))
        object.__setattr__(self, "param_types", tuple(self.param_types))


@dataclass(frozen=True)
class ColumnDef:
    name: str
    type: str
    doc: str = ""
    values: tuple[object, ...] | None = None

    def __post_init__(self) -> None:
        if self.values is not None:
            object.__setattr__(self, "values", tuple(self.values))


@dataclass(frozen=True)
class RoutineDef:
    name: str
    parameters: tuple[str, ...] = ()
    return_type: str = ""
    doc: str = ""
    kind: str = "scalar"
    variadic: bool = False
    parameter_types: tuple[str, ...] = ()
    columns: tuple[ColumnDef, ...] = ()
    min_args: int | None = None  # None when the catalog does not expose defaults.
    oid: int | None = field(default=None, repr=False, compare=False)  # Live PostgreSQL only.

    def __post_init__(self) -> None:
        object.__setattr__(self, "parameters", tuple(self.parameters))
        object.__setattr__(self, "parameter_types", tuple(self.parameter_types))
        object.__setattr__(self, "columns", tuple(self.columns))


@dataclass(frozen=True)
class ForeignKey:
    columns: tuple[str, ...]
    target_table: str
    target_columns: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "target_columns", tuple(self.target_columns))


@dataclass(frozen=True)
class IndexDef:
    name: str
    method: str
    keys: tuple[str | None, ...]  # NULL catalog attribute numbers denote expressions.
    included: tuple[str, ...] = ()
    unique: bool = False
    primary: bool = False
    valid: bool = True
    partial: bool = False
    immediate: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "keys", tuple(self.keys))
        object.__setattr__(self, "included", tuple(self.included))

    @property
    def detail(self) -> str:
        keys = ", ".join(quote_identifier(key) if key is not None else "(expression)" for key in self.keys)
        label = "primary key" if self.primary else "unique index" if self.unique else "index"
        detail = f"{label} · {self.method} ({keys})"
        if self.included:
            detail += " INCLUDE (" + ", ".join(map(quote_identifier, self.included)) + ")"
        flags = [name for flag, name in ((self.partial, "partial"), (not self.valid, "invalid"),
                                        (self.unique and not self.immediate, "deferrable")) if flag]
        return " · ".join((detail, *flags))


@dataclass(frozen=True)
class CatalogObject:
    """A named PostgreSQL object that is not an ordinary query relation."""

    name: str
    kind: str
    detail: str = ""
    doc: str = ""
    columns: tuple[ColumnDef, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))


@dataclass(frozen=True)
class TableDef:
    name: str
    doc: str = ""
    columns: tuple[ColumnDef, ...] = ()
    foreign_keys: tuple[ForeignKey, ...] = ()
    kind: str = "table"
    indexes: tuple[IndexDef, ...] = ()
    partition_parent: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "foreign_keys", tuple(self.foreign_keys))
        object.__setattr__(self, "indexes", tuple(self.indexes))


@dataclass(frozen=True)
class PoolColumn(ColumnDef):
    tables: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        object.__setattr__(self, "tables", tuple(self.tables))


@dataclass(frozen=True)
class OpenTable:
    dataset: str
    identifier: str


@dataclass(frozen=True, slots=True)
class PgVisibility:
    """Connection-local relation binding, captured under the effective role."""
    search_path: tuple[str, ...] = ()
    bare_tables: frozenset[str] = frozenset()
    database: str = ""
    complete_tables: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SchemaContext:
    tables: tuple[TableDef, ...] = ()
    fns: tuple[FnDef, ...] = ()
    default_schema: str | None = None
    routines: tuple[RoutineDef, ...] = ()
    objects: tuple[CatalogObject, ...] = ()
    pg_visibility: PgVisibility | None = None
    dialect: str = "postgres"
    pool: tuple[PoolColumn, ...] = field(init=False)
    _fns_by_name: Mapping[str, FnDef] = field(init=False, repr=False, compare=False)
    _fks_by_table: Mapping[str, tuple[ForeignKey, ...]] = field(init=False, repr=False, compare=False)
    _visible_tables: dict[str, dict[tuple[str, ...], TableDef | None]] = field(
        default_factory=dict, init=False, repr=False, compare=False,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "tables", tuple(self.tables))
        object.__setattr__(self, "fns", tuple(self.fns))
        object.__setattr__(self, "routines", tuple(self.routines))
        object.__setattr__(self, "objects", tuple(self.objects))
        object.__setattr__(self, "_fns_by_name", MappingProxyType(_registry(self.fns)))
        columns: dict[str, tuple[ColumnDef, list[str]]] = {}
        for table in self.tables:
            for column in table.columns:
                if column.name in columns:
                    columns[column.name][1].append(table.name)
                else:
                    columns[column.name] = (column, [table.name])
        object.__setattr__(self, "pool", tuple(
            PoolColumn(column.name, column.type, column.doc, column.values, tuple(tables))
            for column, tables in columns.values()
        ))
        object.__setattr__(self, "_fks_by_table", MappingProxyType({
            table.name: table.foreign_keys for table in self.tables if table.foreign_keys
        }))

    def visible_table(self, parts: tuple[str, ...], dialect: str) -> TableDef | None:
        """Exact physical binding in this snapshot, never a unique-leaf search-path guess."""
        local = dialect in {'sqlite', 'd1', 'duckdb'}
        index = self._visible_tables.get(dialect)
        if index is None:
            result: dict[tuple[str, ...], TableDef | None] = {}
            default = self.default_schema.translate(_ASCII_FOLD) if local and self.default_schema else self.default_schema
            for table in self.tables:
                path = relation_parts(table.name, dialect=dialect)
                if not path:
                    continue
                if local:
                    path = tuple(p.translate(_ASCII_FOLD) for p in path)
                spellings = {path}
                if local and len(path) == 1:
                    # Local catalogs publish default-schema tables by leaf; main is the built-in default.
                    spellings.add((default or 'main', *path))
                if dialect == 'postgres' and self.pg_visibility is not None:
                    if table.name in self.pg_visibility.bare_tables:
                        spellings.add(path[-1:])
                    if (len(path) == 2 and path[0] in self.pg_visibility.search_path
                            and re.fullmatch(r'pg_temp_[0-9]+', path[0])):
                        spellings.add(('pg_temp', path[1]))
                else:
                    if len(path) == 2 and path[0] == default:
                        spellings.add(path[-1:])
                    if dialect == 'postgres' and len(path) == 2 and re.fullmatch(r'pg_temp(?:_[0-9]+)?', path[0]):
                        spellings.update((path[-1:], ('pg_temp', path[-1])))
                for name in spellings:
                    result[name] = None if name in result else table
            # Do not expose a partial index to other readers of this immutable snapshot.
            index = self._visible_tables.setdefault(dialect, result)
        if dialect == 'postgres' and len(parts) == 3 and self.pg_visibility and self.pg_visibility.database:
            if parts[0] != self.pg_visibility.database:
                return None
            parts = parts[1:]
        elif dialect == 'duckdb' and len(parts) == 3 and parts[0].translate(_ASCII_FOLD) == 'memory':
            parts = parts[1:]
        return index.get(tuple(p.translate(_ASCII_FOLD) for p in parts) if local else parts)

    def has_complete_columns(self, table: TableDef) -> bool:
        """A restricted PostgreSQL role can see a relation but only some of its columns."""
        if self.pg_visibility is not None:
            return table.name in self.pg_visibility.complete_tables
        return bool(table.columns)

    def table_by_name(self, name: str, *, dialect: str | None = None) -> TableDef | None:
        if dialect is None:
            dialect = self.dialect
        if dialect == 'postgres':
            parts = relation_parts(name, dialect=dialect)
            return self.visible_table(parts, dialect) if parts else None
        exact = next((table for table in self.tables if table.name == name), None)
        if exact is not None:
            return exact
        parts = relation_parts(name, dialect=dialect)
        if parts is None:
            return None
        if table := self.visible_table(parts, dialect):
            return table
        equivalent = next((table for table in self.tables if relation_parts(table.name, dialect=dialect) == parts), None)
        if equivalent is not None:
            return equivalent
        if len(parts) == 1 and self.default_schema is not None:
            preferred = next((table for table in self.tables
                              if relation_parts(table.name, dialect=dialect) == (self.default_schema, parts[0])), None)
            if preferred is not None:
                return preferred
        matches = [table for table in self.tables
                   if (candidate := relation_parts(table.name, dialect=dialect)) is not None
                   and len(parts) == 1 and candidate[-1] == parts[0]]
        return matches[0] if len(matches) == 1 else None

    def foreign_keys_from(self, table: str) -> tuple[ForeignKey, ...]:
        """Declared outgoing keys for a canonical catalog table name."""
        return self._fks_by_table.get(table, ())

    def column_by_name(self, name: str) -> PoolColumn | None:
        return next((column for column in self.pool if column.name == name), None)

    def fn_by_name(self, name: str) -> FnDef | None:
        return self._fns_by_name.get(name.lower())


class SqlError(ValueError):
    def __init__(self, message: str, *, line: int = 1, span: tuple[int, int] | None = None,
                 in_definition: bool = False) -> None:
        super().__init__(message)
        self.line = line
        self.span = span
        self.in_definition = in_definition


def line_column(text: str, offset: int) -> tuple[int, int]:
    """One-based Unicode coordinates; CRLF is one logical line ending."""
    line = 1 + text.count("\n", 0, offset) + text.count("\r", 0, offset) - text.count("\r\n", 0, offset)
    return line, offset - max(text.rfind("\n", 0, offset), text.rfind("\r", 0, offset))


@dataclass(frozen=True)
class SQLIssue:
    line: int
    message: str
    span: tuple[int, int] | None = None
    in_definition: bool = False


# Offsets in the input followed by the replacement length in the output.
SQLEdit = tuple[int, int, int]


def copied_span(span: tuple[int, int], edits: Sequence[SQLEdit]) -> tuple[int, int] | None:
    """Invert an output range only if it lies entirely in one untouched input slice.

    A point belongs to the character on its right. For EOF the caller maps the
    preceding character instead, so generated endings cannot claim a source point.
    """
    start, end = span
    delta = 0
    for a, b, size in edits:
        output = a + delta
        if start < output:
            return (start - delta, end - delta) if end <= output else None
        if start < output + size:
            return None
        delta += size - (b - a)
    return start - delta, end - delta


@dataclass(frozen=True)
class SQLDocument:
    sql: str
    statements: tuple[str, ...]
    errors: tuple[SQLIssue, ...]
    ranges: tuple[tuple[int, int], ...] = ()  # Statement bounds in sql (after expansion).
    edits: tuple[SQLEdit, ...] = ()  # Top-level saved calls; bodies have no literal source map.


@dataclass(frozen=True)
class Token:
    kind: str
    text: str
    start: int
    end: int


_PG_LINE_END = re.compile(r"[\r\n]")
_WORD = re.compile(r"(?:[^\W\d]|_)[\w$]*", re.UNICODE)
# PostgreSQL's scanner admits every high byte at either identifier position.
_PG_WORD = re.compile(r"(?:[A-Za-z_]|[^\x00-\x7f])(?:[A-Za-z0-9_$]|[^\x00-\x7f])*")
# Both native dollar-quote dialects also admit high bytes in their tags.
_DOLLAR = re.compile(r"(?<![^\x00-\x7f\s])\$(?:(?:[A-Za-z_]|[^\x00-\x7f])(?:[A-Za-z_0-9]|[^\x00-\x7f])*)?\$")
_NUMBER = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_OPERATORS = frozenset("+-*/<>=~!@#%^&|`?")
_TRIVIA = frozenset({"whitespace", "comment"})
_IDENTIFIERS = frozenset({"word", "quoted_identifier"})


def is_identifier(text: str) -> bool:
    """Whether text is one unquoted SQL identifier (not a qualified name)."""
    return bool(_WORD.fullmatch(text))


PARAMETER_TYPES = frozenset({"expression", "identifier", "relation"})


def parse_parameters(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Parse the local form's name[:kind] signature without SQL execution."""
    if not text.strip():
        return (), ()
    names: list[str] = []
    types: list[str] = []
    for part in text.split(","):
        name, separator, kind = part.strip().partition(":")
        name = name.strip()
        kind = kind.strip() if separator else "expression"
        if not is_identifier(name) or kind not in PARAMETER_TYPES:
            raise SqlError("Parameters must be name, name:expression, name:identifier or name:relation.")
        if name in names:
            raise SqlError(f"Duplicate parameter: {name}.")
        names.append(name)
        types.append(kind)
    return tuple(names), tuple(types) if any(kind != "expression" for kind in types) else ()


def format_parameters(fn: FnDef) -> str:
    return ", ".join(name if kind == "expression" else f"{name}:{kind}"
                     for name, kind in zip(fn.params, parameter_types(fn)))


def parameter_types(fn: FnDef) -> tuple[str, ...]:
    if fn.param_types and (len(fn.param_types) != len(fn.params)
                           or any(kind not in PARAMETER_TYPES for kind in fn.param_types)):
        raise SqlError(f"{fn.name}() parameter types must match its names and use expression, identifier or relation.")
    return fn.param_types or ("expression",) * len(fn.params)


def quote_identifier(name: str) -> str:
    if not name or "\x00" in name:
        raise SqlError("An SQL identifier must be nonempty and cannot contain NUL.")
    return '"' + name.replace('"', '""') + '"'


def lex_sql(text: str, *, dialect: str = "postgres", allow_incomplete: bool = False) -> tuple[Token, ...]:
    """Lex SQL without interpreting grammar or modifying spelling.

    Ordinary literals use doubled quotes; PostgreSQL E'...' additionally uses
    backslash escapes, nested block comments and tagged dollar bodies. SQLite
    uses nonnested comments, backtick/bracket identifiers and ordinary strings.
    Only editor callers opt into retaining an unterminated region as its original token kind.
    """
    tokens: list[Token] = []
    i = 0
    size = len(text)
    sqlite = dialect == "sqlite"
    postgres = dialect == "postgres"
    word = _PG_WORD if postgres else _WORD
    while i < size:
        start = i
        char = text[i]
        if char.isspace() and (not postgres or char.isascii()):
            i += 1
            while i < size and text[i].isspace() and (not postgres or text[i].isascii()):
                i += 1
            kind = "whitespace"
        elif text.startswith("--", i):
            # PostgreSQL and DuckDB end a line comment at CR or LF; SQLite requires LF.
            if not sqlite:
                end = _PG_LINE_END.search(text, i + 2)
                i = end.start() if end else size
            else:
                end = text.find("\n", i + 2)
                i = size if end < 0 else end
            kind = "comment"
        elif text.startswith("/*", i):
            i += 2
            depth = 1
            while i < size and depth:
                if not sqlite and text.startswith("/*", i):
                    depth += 1
                    i += 2
                elif text.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth and not allow_incomplete:
                raise SqlError("Unterminated block comment.", line=line_column(text, start)[0], span=(start, start + 2))
            kind = "comment"
        elif char in "'\"" or (sqlite and char in "`[") or (
            not sqlite and char in "eE" and i + 1 < size and text[i + 1] == "'"
            and (i == 0 or not _word_char(text[i - 1]))
        ):
            escaped = not sqlite and char in "eE"
            if escaped:
                i += 1
            quote = text[i]
            closing = "]" if quote == "[" else quote
            kind = "string" if quote == "'" else "quoted_identifier"
            i += 1
            while i < size:
                if escaped and text[i] == "\\":
                    i = min(i + 2, size)
                elif text[i] == closing:
                    i += 1
                    if quote != "[" and i < size and text[i] == closing:
                        i += 1
                    else:
                        break
                else:
                    i += 1
            else:
                if not allow_incomplete:
                    raise SqlError(f"Unterminated {kind.replace('_', ' ')}.", line=line_column(text, start)[0],
                                   span=(start, start + (2 if escaped else 1)))
        elif not sqlite and char == "$" and (match := _DOLLAR.match(text, i)):
            delimiter = match.group()
            end = text.find(delimiter, match.end())
            if end < 0 and not allow_incomplete:
                raise SqlError("Unterminated dollar-quoted body.", line=line_column(text, start)[0], span=(start, match.end()))
            i = size if end < 0 else end + len(delimiter)
            kind = "dollar_string"
        elif (char == "@" and (i == 0 or not _word_char(text[i - 1]))
              and (match := _WORD.match(text, i + 1))):
            i = match.end()
            kind = "parameter"
        elif match := word.match(text, i):
            i = match.end()
            kind = "word"
        elif match := _NUMBER.match(text, i):
            i = match.end()
            kind = "number"
        elif char in _OPERATORS:
            i += 1
            while i < size and text[i] in _OPERATORS:
                if sqlite and text[i] == "`":
                    break
                if text.startswith("--", i) or text.startswith("/*", i):
                    break
                if text[i] == "@" and _WORD.match(text, i + 1) and text[start:i] not in {"<", "@"}:
                    break
                i += 1
            kind = "symbol"
        else:
            i += 1
            kind = "symbol"
        tokens.append(Token(kind, text[start:i], start, i))
    return tuple(tokens)


def _word_char(char: str) -> bool:
    return char.isalnum() or char in "_$"


def _significant(text: str, *, dialect: str = "postgres") -> tuple[Token, ...]:
    return tuple(token for token in lex_sql(text, dialect=dialect) if token.kind not in _TRIVIA)


def _identifier(token: Token) -> str:
    if token.kind != "quoted_identifier":
        return token.text.lower()
    quote = token.text[0]
    value = token.text[1:-1]
    return value if quote == "[" else value.replace(quote * 2, quote)


def relation_parts(name: str, *, dialect: str = "postgres") -> tuple[str, ...] | None:
    try:
        tokens = _significant(name, dialect=dialect)
    except SqlError:
        return None
    if not tokens or len(tokens) % 2 == 0:
        return None
    parts: list[str] = []
    for index, token in enumerate(tokens):
        if index % 2:
            if token.text != ".":
                return None
        elif token.kind in _IDENTIFIERS:
            part = _identifier(token)
            if not part or "\x00" in part:
                return None
            parts.append(part)
        else:
            return None
    return tuple(parts)


def relation_name(*parts: str) -> str:
    if not parts:
        raise SqlError("A relation name requires an identifier.")
    return ".".join(quote_identifier(part) for part in parts)


@dataclass(frozen=True)
class StatementSpan:
    """Token indices: [start, stop) includes comments but not outer whitespace.

    head is the first non-comment token; terminator is the top-level semicolon, if any.
    """
    start: int
    head: int
    stop: int
    terminator: int | None


def statement_spans(tokens: Sequence[Token], *, dialect: str = "postgres") -> Iterable[StatementSpan]:
    """Identify native statement boundaries in one lossless token stream."""
    start = head = None
    stop = 0
    parentheses = compound_depth = 0
    previous_word = ""
    prefix: list[str] = []
    body_boundary = False
    for i, token in enumerate(tokens):
        if token.kind == "whitespace":
            continue
        if token.text == ";" and not parentheses and not compound_depth:
            if start is not None and head is not None:
                yield StatementSpan(start, head, stop, i)
            start = head = None
            previous_word = ""
            prefix.clear()
            body_boundary = False
            continue
        if start is None:
            start = i
        stop = i + 1
        if token.kind == "comment":
            continue
        if head is None:
            head = i
        word = token.text.upper() if token.kind == "word" else ""
        if dialect == "sqlite":
            if len(prefix) < 3:
                prefix.append(word)
            opens = (word == "BEGIN" and not compound_depth and
                     (prefix[:2] == ["CREATE", "TRIGGER"] or prefix in (
                         ["CREATE", "TEMP", "TRIGGER"], ["CREATE", "TEMPORARY", "TRIGGER"])))
        else:
            opens = word == "ATOMIC" and previous_word == "BEGIN"
        if opens:
            compound_depth += 1
        elif compound_depth and word == "END" and body_boundary:
            # Only END at the beginning of a body statement closes a routine or
            # trigger. CASE ... END and a column labelled AS END are inside it.
            compound_depth -= 1
        elif token.text == "(":
            parentheses += 1
        elif token.text == ")":
            parentheses = max(0, parentheses - 1)
        body_boundary = opens or token.text == ";"
        previous_word = word
    if start is not None and head is not None:
        yield StatementSpan(start, head, stop, None)


def statement_ranges(text: str, *, dialect: str) -> Iterable[tuple[int, int]]:
    """Half-open character ranges of precisely the strings supplied for execution."""
    tokens = lex_sql(text, dialect=dialect)
    for span in statement_spans(tokens, dialect=dialect):
        yield tokens[span.start].start, tokens[span.stop - 1].end


def statement_at(text: str, offset: int, *, dialect: str) -> tuple[int, int] | None:
    """Return authored bounds of the statement under the caret; never choose its neighbour."""
    tokens = lex_sql(text, dialect=dialect, allow_incomplete=True)
    for span in statement_spans(tokens, dialect=dialect):
        start, end = tokens[span.start].start, tokens[span.stop - 1].end
        stop = tokens[span.terminator].end if span.terminator is not None else end
        if start <= offset < stop or offset == stop == len(text):
            return start, end
    return None


def split_statements(text: str, *, dialect: str = "postgres") -> tuple[str, ...]:
    return tuple(text[start:end] for start, end in statement_ranges(text, dialect=dialect))


def cte_declarations(tokens: Sequence[Token], *, detached_headers: bool = False) -> Iterable[tuple[int, int]]:
    """Yield (name, body opening) indices in significant tokens, not references.

    In particular, ``WITH name(col) AS (...)`` does not call name(). Track
    body parentheses so commas in a SELECT list cannot introduce declarations.
    Unrecognized native syntax stays the database's concern.
    When inspecting an unrendered template, sibling separators can be generated
    or conditional. Recognize detached top-level headers for identification only.
    """
    candidate = -1
    body = -1
    stack: list[bool] = []
    for i, token in enumerate(tokens):
        if (i == candidate or detached_headers and not stack) and token.kind in _IDENTIFIERS:
            j = i + 1
            if j < len(tokens) and tokens[j].text == "(":
                # Column aliases, not arbitrary parenthesized expressions.
                j += 1
                while (j + 1 < len(tokens) and tokens[j].kind in _IDENTIFIERS
                       and tokens[j + 1].text == ","):
                    j += 2
                if (j + 1 >= len(tokens) or tokens[j].kind not in _IDENTIFIERS
                        or tokens[j + 1].text != ")"):
                    continue
                j += 2
            if j < len(tokens) and tokens[j].text.upper() == "AS":
                j += 1
                if j < len(tokens) and tokens[j].text.upper() == "NOT":
                    j += 1
                    if j >= len(tokens) or tokens[j].text.upper() != "MATERIALIZED":
                        continue
                if j < len(tokens) and tokens[j].text.upper() == "MATERIALIZED":
                    j += 1
                if j < len(tokens) and tokens[j].text == "(":
                    body = j
                    yield i, j
        if token.kind == "word" and token.text.upper() == "WITH":
            candidate = i + 1
            if candidate < len(tokens) and tokens[candidate].text.upper() == "RECURSIVE":
                candidate += 1
        elif token.text == "(":
            stack.append(i == body)
        elif token.text == ")" and stack and stack.pop():
            if i + 1 < len(tokens) and tokens[i + 1].text == ",":
                candidate = i + 2


# These are lexical relation boundaries, not a grammar/keyword whitelist. A
# database may accept other syntax; only known saved calls at these sites expand.
_FROM_END = frozenset({
    "WHERE", "GROUP", "HAVING", "WINDOW", "QUALIFY", "ORDER", "LIMIT", "OFFSET",
    "FETCH", "FOR", "UNION", "INTERSECT", "EXCEPT", "RETURNING", "SET",
})
_ALIAS_BOUNDARY = _FROM_END | frozenset({
    "JOIN", "LEFT", "RIGHT", "FULL", "INNER", "OUTER", "CROSS", "NATURAL",
    "ON", "USING", "WITH", "TABLESAMPLE", "AS", "PIVOT", "UNPIVOT", "SELECT",
})


@dataclass
class _RelationFrame:
    query: bool = False
    in_from: bool = False
    expect: bool = False


def _relation_sites(tokens: Sequence[Token], *, dialect: str = "postgres") -> Iterable[int]:
    """Find relation heads, including comma lists and parenthesized joins.

    Each expression parenthesis gets a fresh frame, so FROM in extract/trim and
    commas in arrays, calls, windows or subqueries never act on an outer FROM.
    """
    # A CTE body is a query even when it starts with DuckDB's FROM-first
    # syntax. Ordinary expression parentheses must not inherit this state.
    query_openings = {opening for _, opening in cte_declarations(tokens)}
    frames = [_RelationFrame()]
    for index, token in enumerate(tokens):
        frame = frames[-1]
        text = token.text
        word = text.upper() if token.kind == "word" else ""
        if (word == "UPDATE" or dialect == "duckdb" and word == "FROM") and (
                not index or tokens[index - 1].text == ";"):
            frame.query = True
        if text in {"(", "[", "{"} and token.kind == "symbol":
            relation_group = frame.expect and text == "("
            frame.expect = False
            frames.append(_RelationFrame(query=index in query_openings, in_from=relation_group, expect=relation_group))
        elif text in {")", "]", "}"} and token.kind == "symbol":
            if len(frames) > 1:
                frames.pop()
        elif text == ";" and token.kind == "symbol":
            frames = [_RelationFrame()]
        elif word in {"SELECT", "DELETE", "WITH"} and not (word == "WITH" and frame.in_from and not frame.expect):
            frame.query = True
            frame.in_from = False
            frame.expect = False
        elif (word == "FROM" and frame.query
              and not (index and tokens[index - 1].kind == "word" and tokens[index - 1].text.upper() == "DISTINCT")):
            frame.in_from = True
            frame.expect = True
        elif word in _FROM_END:
            frame.in_from = False
            frame.expect = False
        elif word == "JOIN" and frame.in_from:
            frame.expect = True
        elif text == "," and token.kind == "symbol" and frame.in_from:
            frame.expect = True
        elif frame.expect:
            if word in {"LATERAL", "ONLY"}:
                continue
            if token.kind in _IDENTIFIERS or token.kind == "parameter":
                yield index
            frame.expect = False


def _relation_end(tokens: tuple[Token, ...], start: int) -> int:
    end = start + 1
    while end + 1 < len(tokens) and tokens[end].text == "." and tokens[end + 1].kind in _IDENTIFIERS:
        end += 2
    return end


def _alias(tokens: tuple[Token, ...], index: int) -> Token | None:
    if index < len(tokens) and tokens[index].kind == "word" and tokens[index].text.upper() == "AS":
        index += 1
    if index < len(tokens):
        token = tokens[index]
        if token.kind == "quoted_identifier" or (token.kind == "word" and token.text.upper() not in _ALIAS_BOUNDARY):
            return token
    return None


def open_tables(text: str, *, dialect: str = "postgres") -> tuple[OpenTable, ...]:
    """Best-effort lexical completion hints, never SQL validation or execution."""
    try:
        tokens = _significant(text, dialect=dialect)
    except SqlError:
        return ()
    tables: list[OpenTable] = []
    for index in _relation_sites(tokens, dialect=dialect):
        if tokens[index].kind not in _IDENTIFIERS:
            continue
        end = _relation_end(tokens, index)
        dataset = text[tokens[index].start:tokens[end - 1].end]
        if end < len(tokens) and tokens[end].text == "(":
            try:
                end, _ = _arguments(text, tokens, end, dataset)
            except SqlError:
                continue
            end += 1
        alias = _alias(tokens, end)
        tables.append(OpenTable(dataset, _identifier(alias) if alias else _identifier(tokens[_relation_end(tokens, index) - 1])))
    return tuple(tables)


MAX_FUNCTION_DEPTH = 16
MAX_FUNCTION_EXPANSIONS = 256
MAX_EXPANDED_SQL = 1_000_000
Functions = Mapping[str, FnDef] | Iterable[FnDef]


def _registry(functions: Functions) -> dict[str, FnDef]:
    registry: dict[str, FnDef] = {}
    for fn in functions.values() if isinstance(functions, Mapping) else functions:
        key = fn.name.lower()
        if key in registry:
            raise SqlError(f'Saved function names are case-insensitive: "{fn.name}" conflicts with "{registry[key].name}".')
        registry[key] = fn
    return registry


def _with_function(fn: FnDef, functions: Functions) -> dict[str, FnDef]:
    registry = _registry(functions)
    key = fn.name.lower()
    existing = registry.get(key)
    if existing is not None and existing.name != fn.name:
        raise SqlError(f'Saved function names are case-insensitive: "{fn.name}" conflicts with "{existing.name}".')
    registry[key] = fn
    return registry


def _function_body(fn: FnDef, *, dialect: str = "postgres") -> str:
    if not is_identifier(fn.name):
        raise SqlError("A saved function name must be one bare SQL identifier.")
    if any(not is_identifier(param) for param in fn.params):
        raise SqlError(f"{fn.name}() parameters must be bare SQL identifiers.")
    if len(set(fn.params)) != len(fn.params):
        raise SqlError(f"{fn.name}() has duplicate parameters.")
    types = dict(zip(fn.params, parameter_types(fn)))
    statements = split_statements(fn.body, dialect=dialect)
    if len(statements) != 1:
        raise SqlError(f"{fn.name}() must contain exactly one SELECT, WITH, VALUES or TABLE query.")
    body = statements[0]
    tokens = _significant(body, dialect=dialect)
    if tokens[0].kind != "word" or tokens[0].text.upper() not in {"SELECT", "WITH", "VALUES", "TABLE"}:
        raise SqlError(f"{fn.name}() body must be a SELECT, WITH, VALUES or TABLE query.")
    for _, opening in cte_declarations(tokens):
        if opening + 1 < len(tokens) and tokens[opening + 1].text.upper() in {"INSERT", "UPDATE", "DELETE", "MERGE"}:
            raise SqlError(f"{fn.name}() cannot contain a data-modifying CTE.")
    if tokens[0].text.upper() == "WITH":
        depth = 0
        for token in tokens[1:]:
            if token.kind == "symbol" and token.text == "(":
                depth += 1
            elif token.kind == "symbol" and token.text == ")":
                depth -= 1
            elif depth == 0 and token.kind == "word":
                if token.text.upper() in {"SELECT", "VALUES", "TABLE"}:
                    break
                if token.text.upper() in {"INSERT", "UPDATE", "DELETE", "MERGE"}:
                    raise SqlError(f"{fn.name}() must return a query, not a data-modifying statement.")
    relation_sites = set(_relation_sites(tokens, dialect=dialect))
    for index, token in enumerate(tokens):
        if token.kind != "parameter":
            continue
        line = body.count("\n", 0, token.start) + 1
        if token.text[1:] not in fn.params:
            raise SqlError(f"{fn.name}() has undeclared parameter {token.text}.", line=line)
        previous = tokens[index - 1] if index else None
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        identifier_slot = (
            index in relation_sites
            or previous is not None and previous.kind == "word" and previous.text.upper() in {"AS", "TABLE", "WITH", "RECURSIVE"}
            or previous is not None and previous.text == "."
            or following is not None and following.text == "."
            or following is not None and following.text == "("
        )
        if identifier_slot and types[token.text[1:]] == "expression":
            raise SqlError(f"{token.text} is an expression parameter, not an SQL identifier.", line=line)
    return body


def _arguments(text: str, tokens: tuple[Token, ...], opening: int, name: str) -> tuple[int, list[tuple[int, int]]]:
    closing = {"(": ")", "[": "]", "{": "}"}
    stack = [")"]
    args: list[tuple[int, int]] = []
    start = tokens[opening].end
    has_value = False

    def argument(stop: int) -> tuple[int, int]:
        left = start
        while left < stop and text[left].isspace():
            left += 1
        while stop > left and text[stop - 1].isspace():
            stop -= 1
        return left, stop

    for index in range(opening + 1, len(tokens)):
        token = tokens[index]
        value = token.text
        if token.kind == "symbol":
            if value == ";":
                raise SqlError(f"An argument to {name}() cannot contain a statement separator.", span=(token.start, token.end))
            if value in closing:
                stack.append(closing[value])
            elif value in {")", "]", "}"}:
                if value != stack[-1]:
                    raise SqlError(f"Mismatched argument delimiter in {name}().", span=(token.start, token.end))
                stack.pop()
                if not stack:
                    if has_value:
                        args.append(argument(token.start))
                    elif args:
                        raise SqlError(f"{name}() has an empty argument.", span=(token.start, token.end))
                    return index, args
            elif value == "," and len(stack) == 1:
                if not has_value:
                    raise SqlError(f"{name}() has an empty argument.", span=(token.start, token.end))
                args.append(argument(token.start))
                start = token.end
                has_value = False
                continue
        has_value = True
    raise SqlError(f"A call to {name}() needs a closing ')'.", span=(len(text), len(text)))


def _bound_argument(text: str, kind: str, *, dialect: str) -> str:
    if kind == "expression":
        # The newline prevents a trailing line comment swallowing the closer.
        return "(" + text + "\n)"
    tokens = lex_sql(text, dialect=dialect)
    if any(token.kind == "comment" for token in tokens):
        raise SqlError(f"A {kind} argument cannot contain SQL comments.")
    parts = relation_parts(text, dialect=dialect)
    maximum = 1 if kind == "identifier" else 3
    if parts is None or not 1 <= len(parts) <= maximum:
        shape = "one column/name" if kind == "identifier" else "a table, schema.table or catalog.schema.table"
        raise SqlError(f"A {kind} argument must be {shape}, not an SQL expression.")
    return relation_name(*parts)


def _substitute(body: str, arguments: Mapping[str, str], *, dialect: str = "postgres") -> str:
    pieces: list[str] = []
    start = 0
    size = len(body)
    for token in lex_sql(body, dialect=dialect):
        if token.kind == "parameter":
            argument = arguments[token.text[1:]]
            size += len(argument) - len(token.text)
            if size > MAX_EXPANDED_SQL:
                raise SqlError("Saved function expansion is too large.")
            pieces.extend((body[start:token.start], argument))
            start = token.end
    pieces.append(body[start:])
    return "".join(pieces)


@dataclass
class _Expansion:
    functions: dict[str, FnDef]
    dialect: str = "postgres"
    count: int = 0

    def expand(self, text: str, stack: tuple[str, ...] = (), depth: int = 0, *,
               edits: list[SQLEdit] | None = None) -> str:
        tokens = _significant(text, dialect=self.dialect)
        pieces: list[str] = []
        start = 0
        size = len(text)
        for index in _relation_sites(tokens, dialect=self.dialect):
            token = tokens[index]
            if token.start < start or index + 1 >= len(tokens) or tokens[index + 1].text != "(":
                continue
            key = _identifier(token)
            if self.dialect == "sqlite":
                key = key.lower()
            fn = self.functions.get(key)
            if fn is None:
                continue
            call = (token.start, token.end)
            try:
                if key in stack:
                    raise SqlError("Saved function cycle: " + " -> ".join((*stack, key)))
                if depth >= MAX_FUNCTION_DEPTH:
                    raise SqlError(f"Saved functions exceed {MAX_FUNCTION_DEPTH} nested calls.")
                self.count += 1
                if self.count > MAX_FUNCTION_EXPANSIONS:
                    raise SqlError(f"Saved functions exceed {MAX_FUNCTION_EXPANSIONS} expansions.")
                end, args = _arguments(text, tokens, index + 1, fn.name)
                if len(args) != len(fn.params):
                    raise SqlError(f"{fn.name}() takes {len(fn.params)} argument(s); got {len(args)}.")
                # Body positions belong to a different document. Only the call
                # itself, or an actual argument of that call, exists in this one.
                try:
                    body = _function_body(fn, dialect=self.dialect)
                except SqlError as exc:
                    raise SqlError(str(exc), span=call, in_definition=True) from None
                bound = {}
                for param, (a, b), kind in zip(fn.params, args, parameter_types(fn)):
                    arg = text[a:b]
                    try:
                        if kind == "expression":
                            arg = self.expand(arg, stack, depth + 1)
                        bound[param] = _bound_argument(arg, kind, dialect=self.dialect)
                    except SqlError as exc:
                        span = (a, b) if exc.span is None else (a + exc.span[0], a + exc.span[1])
                        raise SqlError(str(exc), span=span, in_definition=exc.in_definition) from None
                try:
                    body = self.expand(_substitute(body, bound, dialect=self.dialect), (*stack, key), depth + 1)
                except SqlError as exc:
                    raise SqlError(str(exc), span=call, in_definition=True) from None
                after = end + 1
                if after < len(tokens) and tokens[after].kind == "word" and tokens[after].text.upper() == "WITH":
                    raise SqlError("WITH ORDINALITY is not supported on saved query functions.",
                                   span=(tokens[after].start, tokens[after].end))
                lateral = (index > 0 and tokens[index - 1].kind == "word"
                           and tokens[index - 1].text.upper() == "LATERAL")
                if lateral and self.dialect == "sqlite":
                    raise SqlError("LATERAL is not supported on SQLite saved query functions; correlated arguments are not rewritten.",
                                   span=(tokens[index - 1].start, tokens[index - 1].end))
                replacement = ("" if lateral or self.dialect == "sqlite" else "LATERAL ") + "(" + body + "\n)"
                if _alias(tokens, after) is None:
                    replacement += " AS " + token.text
                size += len(replacement) - (tokens[end].end - token.start)
                if size > MAX_EXPANDED_SQL:
                    raise SqlError("Saved function expansion is too large.")
            except SqlError as exc:
                span = exc.span or call
                raise SqlError(str(exc), line=line_column(text, span[0])[0], span=span,
                               in_definition=exc.in_definition) from None
            pieces.extend((text[start:token.start], replacement))
            start = tokens[end].end
            if edits is not None:
                edits.append((token.start, start, len(replacement)))
        if not pieces:
            return text
        pieces.append(text[start:])
        return "".join(pieces)


def expand_functions(text: str, functions: Functions = (), *, dialect: str = "postgres",
                     edits: list[SQLEdit] | None = None) -> str:
    """Expand saved relations in their native dialect, without SQL translation."""
    return _Expansion(_registry(functions), dialect=dialect).expand(text, edits=edits)


def parse_sql(text: str, functions: Functions = (), *, dialect: str = "postgres") -> SQLDocument:
    """Report lexical/expansion errors only; success is not server validation."""
    edits: list[SQLEdit] = []
    try:
        sql = expand_functions(text, functions, dialect=dialect, edits=edits)
    except SqlError as exc:
        return SQLDocument(text, (), (SQLIssue(exc.line, str(exc), exc.span, exc.in_definition),))
    try:
        ranges = tuple(statement_ranges(sql, dialect=dialect))
        return SQLDocument(sql, tuple(sql[a:b] for a, b in ranges), (), ranges, tuple(edits))
    except SqlError as exc:
        # Never attach offsets from rewritten SQL to the authored input.
        return SQLDocument(text, (), (SQLIssue(exc.line, str(exc), exc.span if sql == text else None),))


def validate_function(fn: FnDef, functions: Functions = (), *, dialect: str = "postgres") -> None:
    registry = _with_function(fn, functions)
    _function_body(fn, dialect=dialect)
    # Lexically valid stand-ins only: this does not query schema or type-check SQL.
    placeholders = ("NULL" if kind == "expression" else '"_parameter"' for kind in parameter_types(fn))
    function_query(fn, ", ".join(placeholders), registry, dialect=dialect)


def function_query(fn: FnDef, arguments: str, functions: Functions = (), *, dialect: str = "postgres") -> str:
    """Produce the same expanded native relation query as a workspace call."""
    registry = _with_function(fn, functions)
    _function_body(fn, dialect=dialect)
    # Check the argument boundary before embedding it in a document. A supplied
    # closing parenthesis must not smuggle an additional statement into preview.
    wrapped = "(" + arguments + "\n)"
    tokens = _significant(wrapped, dialect=dialect)
    end, _ = _arguments(wrapped, tokens, 0, fn.name)
    if end != len(tokens) - 1:
        raise SqlError(f"Unexpected SQL after the arguments to {fn.name}().")
    return expand_functions("SELECT * FROM " + fn.name + wrapped, registry, dialect=dialect)


_TEMPLATE_OPEN = re.compile(r"\{[{%#]")


def has_query_jinja(document: str, *, dialect: str = "postgres", dbt_file: bool = False) -> bool:
    """Detect template markers outside opaque SQL strings and comments."""
    if not _TEMPLATE_OPEN.search(document):
        return False
    if dbt_file:
        return True
    try:
        tokens = lex_sql(document, dialect=dialect)
    except SqlError as exc:
        # An opener before the broken SQL token may introduce escaped template
        # literals. Markers inside that token are just unfinished SQL text.
        if exc.span is None:
            return False
        tokens = lex_sql(document[:exc.span[0]], dialect=dialect)
    return any(token.kind == "symbol" and _TEMPLATE_OPEN.match(document, token.start) for token in tokens)
