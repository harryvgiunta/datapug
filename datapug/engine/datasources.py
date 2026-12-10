"""Native database sources and metadata-only discovery."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import threading
from time import perf_counter
from typing import Any

import psycopg
from psycopg import sql as pg_sql

from datapug.sql import CatalogObject, ColumnDef, ForeignKey, IndexDef, PgVisibility, RoutineDef, SqlError, lex_sql, quote_identifier, relation_name

POSTGRES_VERSION = "18.7"
_RUN_PROBE_SECONDS = 2.0
_TRANSACTION_TIMEOUTS = {"25P03", "25P04"}
_TERMINATED = _TRANSACTION_TIMEOUTS | {"57P01", "57P02", "57P04", "57P05"}


class _PostgresConnection(psycopg.Connection):
    # Set by the execution owner under the source lock. Driver operations such
    # as portal close and transaction exit all use this same wait method.
    wait_deadline: float | None = None
    wait_expired = False

    def wait(self, gen, interval=0.1, timeout=None):
        if self.wait_expired:
            raise psycopg.OperationalError("PostgreSQL reply deadline expired")
        if self.wait_deadline is not None:
            remaining = max(0.0, self.wait_deadline - perf_counter())
            timeout = remaining if timeout is None else min(remaining, timeout)
        try:
            return super().wait(gen, interval=interval, timeout=30.0 if timeout is None else timeout)
        except psycopg.errors._WaitTimeout:
            # No ReadyForQuery: even a cleanup command cannot use this stream.
            self.wait_expired = True
            if self.wait_deadline is None:
                self.close()
            # During execution the source owner closes after joining Cancel.
            raise


class EngineError(ValueError):
    """Safe public failure; position is a one-based character in the submitted SQL (EOF allowed)."""

    def __init__(self, message: str, *, sqlstate: str = "", position: int | None = None) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        self.position = position


@dataclass
class DataSource:
    id: str
    display: str
    doc: str
    kind: str
    dialect: str
    con: Any = field(default=None, repr=False)
    datasets: dict[str, dict] = field(default_factory=dict)
    postgres: dict = field(default_factory=dict, repr=False)
    d1: dict = field(default_factory=dict, repr=False)
    connection_key: str = ""
    default_schema: str | None = None
    server_version: str = ""
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)
    _transaction: bool = field(default=False, repr=False, compare=False)
    routines: tuple[RoutineDef, ...] = ()
    objects: tuple[CatalogObject, ...] = ()
    # Origins belong to this exact live connection and discovery snapshot.
    _pg_origin_catalog: tuple[object, dict[str, dict], dict[tuple[int, int], tuple[str, str]]] | None = field(
        default=None, init=False, repr=False, compare=False,
    )
    workspace_id: str = ""  # Independent scope for an explicitly cloned connection.
    workspace_key: str = ""  # Original durable identity after an in-place edit.
    parquet_columns: tuple[ColumnDef, ...] | None = None  # Original file view at connect, never a session replacement.
    _duck_original_bindings: bool = field(default=False, init=False, repr=False, compare=False)
    pg_visibility: PgVisibility = field(default_factory=PgVisibility, init=False)
    catalog_namespace: str | None = field(default=None, init=False)
    _pg_transient_catalog: bool = field(default=False, init=False, repr=False)

    def pg_field_origins(self, fields: tuple, count: int) -> tuple[tuple[str, str] | None, ...]:
        """Resolve wire fields only against this exact live discovery, including after a refresh."""
        snapshot = self._pg_origin_catalog
        if snapshot and snapshot[0] is self.con and snapshot[1] is self.datasets and len(fields) == count:
            return tuple(snapshot[2].get((oid, attr)) for oid, attr, _, _ in fields)
        return (None,) * count


def load() -> dict[str, DataSource]:
    return {"postgres": DataSource("postgres", "PostgreSQL", "Connect to PostgreSQL or Cloudflare D1, or open a local Parquet file.", "disconnected", "postgres")}


# These are application-authored messages, never server DETAIL/HINT or identifiers.
_SQL_ERRORS = {
    "42601": ("SQL syntax error", "Check clause order, commas between expressions, and matching parentheses near the error position."),
    "42P01": ("Relation does not exist", "Check the table or CTE name, schema qualification, and aliases visible in this query scope."),
    "42703": ("Column does not exist", "Check the column spelling and quoted case against the schema; use alias.column from a visible relation."),
    "42702": ("Ambiguous column reference", "Qualify the reference as alias.column using the intended table or subquery alias."),
    "42P09": ("Ambiguous relation reference", "Give each relation a distinct alias and qualify column references as alias.column."),
    "42803": ("Invalid grouping", "Include every nonaggregate SELECT expression in GROUP BY, including all columns expanded by * or alias.*; aggregate expressions stay out of GROUP BY. Check HAVING and ORDER BY references too."),
    "42883": ("Function or operator does not exist for these types", "Check the function or operator name, argument count and argument types; use explicit casts where appropriate."),
    "42725": ("Ambiguous function call", "Use explicit argument casts and schema qualification to select the intended function signature."),
    "42804": ("SQL type mismatch", "Check expression, operator and target column types; use compatible values or explicit casts."),
    "42846": ("Unsupported type conversion", "Check the source and destination types and choose a supported conversion."),
    "22P02": ("Invalid input for the requested type", "Check the input format and the target type of explicit or implicit casts."),
    "22007": ("Invalid date or time format", "Use a date or time value in a format accepted by the target type."),
    "22008": ("Date or time value out of range", "Check date and time fields and the supported range of the target type."),
    "22003": ("Numeric value out of range", "Check numeric values and arithmetic against the range of the target type."),
    "22012": ("Division by zero", "Check the divisor; use NULLIF with zero if a NULL result is intended."),
    "42501": ("Permission denied", "Check privileges for the requested operation."),
    "25006": ("Read-only execution rejected a write", "Choose Run native SQL only if the write is intended."),
    "57014": ("Query cancelled or deadline exceeded", ""),
    "25P02": ("Transaction is aborted; issue ROLLBACK", "An earlier statement failed. Roll back the transaction before submitting more commands."),
    "23505": ("Unique constraint violation", "Check for duplicate values in a unique or primary key."),
    "23503": ("Foreign key constraint violation", "Check that referenced rows exist and are not still referenced when deleting or updating them."),
    "23502": ("Required column is null", "Supply a non-null value for every required column or use its declared default."),
    "23514": ("Check constraint violation", "Review the table's CHECK conditions and the values supplied by this statement."),
    "23P01": ("Exclusion constraint violation", "Check for conflicting values or overlapping ranges in the constrained columns."),
    "21000": ("Unexpected number of values or rows", "Match the number of expressions to the target columns; scalar subqueries must return at most one row."),
    "22001": ("Value too long", "Check the length of the input against the destination column's limit."),
    "55P03": ("Database resource is locked", "Check competing transactions and release the conflicting lock before running the statement again."),
    "40001": ("Transaction conflict", "Review concurrent changes and roll back an open failed transaction before deciding whether to rerun it."),
    "40P01": ("Deadlock detected", "Roll back the failed transaction and check the order in which concurrent transactions acquire locks."),
    "58P01": ("Source file unavailable", "Check that the source file still exists and is readable."),
    "53300": ("Connection limit reached", "Close unused sessions or ask the database administrator to check available connections."),
    "57P03": ("Source is not accepting connections", "Check the database service status and the selected connection settings."),
    "08001": ("Source unavailable", "Check the selected source, database service status and connection settings."),
    "3F000": ("Schema does not exist", "Check the schema name, quoted case and selected database."),
    "42P02": ("Parameter is not defined", "Check each parameter reference and the values supplied to the statement."),
    "42712": ("Relation name or alias used more than once", "Give each relation occurrence a distinct alias, including in self joins."),
    "28P01": ("Authentication failed", "Check the selected source credentials."),
}


def _sql_error_message(state: str, suffix: str = "") -> str:
    label, hint = _SQL_ERRORS[state]
    return label + suffix + (". Hint: " + hint if hint else "")


_DUCK_ERROR_PATTERNS = tuple((re.compile(pattern), state) for pattern, state in (
    (r'Binder Error: Ambiguous reference to column name ', "42702"),
    (r'Binder Error: (?:column .{1,512} must appear in the GROUP BY clause|(?:GROUP BY|WHERE) clause cannot contain aggregates|Aggregates cannot be present in a GROUP BY clause|Cannot mix aggregates with non-aggregated columns|aggregate function calls cannot be nested)', "42803"),
    (r'Binder Error: (?:Referenced column .{1,512} (?:not found in FROM clause|was not found because the FROM clause is missing)|(?:Table|Values list) .{1,512} does not have a column named)', "42703"),
    (r'(?:Catalog Error: Table with name .{1,512} does not exist|Binder Error: Referenced table .{1,512} not found)', "42P01"),
    (r'(?:Catalog Error: (?:Scalar|Aggregate|Table) Function with name .{1,512} does not exist|Binder Error: No function matches the given name and argument types)', "42883"),
    (r'Binder Error: (?:Cannot mix values of type|Cannot compare values of type|Cannot combine types|Cannot concatenate types)', "42804"),
    (r'Binder Error: (?:table .{1,512} has [0-9]+ columns? but [0-9]+ values? were supplied|Set operations can only apply to expressions with the same number of result columns)', "21000"),
    (r'Constraint Error: (?:Duplicate key .{1,512} violates (?:primary key|unique) constraint|PRIMARY KEY or UNIQUE constraint violation: duplicate key)', "23505"),
    (r'Constraint Error: NOT NULL constraint failed:', "23502"),
    (r'Constraint Error: CHECK constraint failed', "23514"),
    (r'Constraint Error: Violates foreign key constraint', "23503"),
    (r'TransactionContext Error: Current transaction is aborted', "25P02"),
    (r'TransactionContext Error: Conflict on ', "40001"),
    (r'IO Error: Could not set lock on file ', "55P03"),
    (r'IO Error: (?:No files found that match the pattern|Cannot open file .{1,512}: No such file)', "58P01"),
))


def _byte_position(sql: str, offset) -> int | None:
    """Convert a zero-based native UTF-8 byte offset, rejecting split code points."""
    if not isinstance(offset, str) or re.fullmatch(r'[0-9]{1,10}', offset) is None:
        return None
    index = int(offset)
    if sql.isascii():
        return index + 1 if index <= len(sql) else None
    try:
        data = sql.encode('utf-8')
        if index <= len(data):
            return len(data[:index].decode('utf-8')) + 1
    except UnicodeError:
        pass
    return None


def _duck_fields(raw: str) -> dict:
    # Never parse large diagnostic payloads (which can include an entire query).
    if len(raw) <= 16384:
        _, sep, payload = raw.partition(' Error: ')
        if sep and payload.startswith('{'):
            try:
                fields = json.loads(payload)
            except (ValueError, RecursionError):
                pass
            else:
                if isinstance(fields, dict) and isinstance(fields.get('exception_message'), str):
                    return fields
    return {}


def _projection_position(fields, name):
    # A flat list of bare identifiers and literals has no alias, expression,
    # subquery or routine that could own a differently positioned error.
    if (len(fields) % 2 == 0 or any(t.text != ',' for t in fields[1::2])
            or any(t.kind not in {'word', 'string', 'number'} for t in fields[::2])):
        return None
    hits = [t for t in fields[::2] if t.kind == 'word' and t.text.casefold() == name.casefold()]
    return hits[0].start + 1 if len(hits) == 1 and hits[0].text == name else None


def _duck_projection_position(sql: str, message: str, datasets: dict) -> int | None:
    """The relation API omits offsets. Corroborate a simple missing field with the native catalog."""
    missing_from = re.fullmatch(r'Binder Error: Referenced column "(\w{1,128})" was not found because the FROM clause is missing', message)
    match = re.fullmatch(r'Binder Error: Referenced column "(\w{1,128})" not found in FROM clause!\n'
                         r'Candidate bindings: ("\w+"(?:, "\w+")*)', message)
    if missing_from is None and match is None:
        return None
    tokens = [t for t in lex_sql(sql, dialect="duckdb") if t.kind not in {"comment", "whitespace"}]
    if tokens and tokens[-1].text == ";":
        tokens.pop()
    if not tokens or tokens[0].text.upper() != 'SELECT':
        return None
    if missing_from is not None:
        fields = tokens[1:]
        name = missing_from[1]
    else:
        assert match is not None
        if (len(tokens) < 4 or tokens[-2].text.upper() != 'FROM' or tokens[-1].text.lower() != 'data'
                or not (entry := datasets.get('data'))):
            return None
        columns = {column.name for column in entry['columns']}
        name = match[1]
        if name in columns or not all(candidate in columns for candidate in re.findall(r'"(\w+)"', match[2])):
            return None
        fields = tokens[1:-2]
    return _projection_position(fields, name)


def _duck_position(sql, fields, state, *, parsing):
    if state == '42601':
        # extract_statements' PostgreSQL-derived parser counts characters. The
        # DuckDB binder and SQLite offsets below count UTF-8 bytes instead.
        offset = fields.get('position')
        if not parsing or not isinstance(offset, str) or not re.fullmatch(r'[0-9]{1,10}', offset):
            return None
        point = int(offset)
        reason = fields['exception_message']
        if reason == 'syntax error at end of input':
            return point + 1 if point == len(sql) else None
        token = re.fullmatch(r'syntax error at or near "(.{1,512})"', reason)
        return point + 1 if token and sql.startswith(token[1], point) else None
    position = _byte_position(sql, fields.get('position'))
    if position is None:
        return None
    # A stored view or macro can report coordinates in its own definition. For
    # binding errors corroborate the named token at the native offset; never
    # search the caller's text for a plausible replacement location.
    if state == '22P02':
        # Confirm the rejected literal and cast in this SQL, not in a stored expression.
        try:
            tokens = [t for t in lex_sql(sql, dialect='duckdb') if t.kind not in {'comment', 'whitespace'}]
        except SqlError:
            return None
        for i, token in enumerate(tokens):
            if token.start != position - 1:
                continue
            if token.text.upper() == 'CAST' and i + 2 < len(tokens) and tokens[i + 1].text == '(':
                literal = tokens[i + 2]
            elif sql.startswith('::', token.start) and i:
                literal = tokens[i - 1]
            else:
                return None
            if literal.kind == 'string' and literal.text.startswith("'"):
                value = literal.text[1:-1].replace("''", "'")
                if fields['exception_message'].startswith(f"Could not convert string '{value}' to "):
                    return position
            break
        return None
    message = fields['exception_message']
    qualified = (re.match(r'(?:Table|Values list) "([^"\r\n]{1,512})" does not have a column named "([^"\r\n]{1,512})"(?:\n|$)', message)
                 if state == '42703' else None)
    name = fields.get('name')
    if qualified:
        name = qualified[2]
    elif not name and state in {'42702', '42703', '42P01', '42803', '42883'}:
        match = re.match(r'(?:Ambiguous reference to column name |Referenced table |column )"([^"\r\n]{1,512})"|No function matches the given name and argument types \'([\w$]+)\(', message)
        name = next((part for part in match.groups() if part is not None), None) if match else None
    if not isinstance(name, str) or not name or len(name) > 512:
        return None
    try:
        tokens = iter(t for t in lex_sql(sql, dialect='duckdb') if t.kind not in {'comment', 'whitespace'})
        token = next((t for t in tokens if t.start >= position - 1), None)
    except SqlError:
        return None
    if token is None or token.start != position - 1:
        return None
    if token.kind == 'symbol' and state == '42883' and token.text == name:
        return position
    # The native offset can name the beginning of schema.table.column.
    # Walk only this identifier, never search another reference for the name.
    components = []
    while token and token.kind in {'word', 'quoted_identifier'}:
        spelling = token.text if token.kind == 'word' else token.text[1:-1].replace('""', '"')
        components.append((spelling, token.start + 1))
        dot = next(tokens, None)
        if not dot or dot.text != '.':
            break
        token = next(tokens, None)
    def matches(actual, reported):
        return actual == reported or (actual.isascii() and reported.isascii() and actual.lower() == reported.lower())
    if qualified:
        if len(components) >= 2 and matches(components[-2][0], qualified[1]) and matches(components[-1][0], name):
            return components[-1][1]
    elif components:
        if state in {'42P01', '42883'} and matches(components[-1][0], name):
            return components[-1][1]
        if matches(components[0][0], name):
            return position
    return None


def _pg_column_position(sql: str, position: int, primary: str | None) -> int:
    # PostgreSQL points at the start of the ColumnRef, including its qualifier.
    # Only refine the native point for this bounded, unambiguous message form.
    if not isinstance(primary, str) or len(primary) > 512:
        return position
    match = re.fullmatch(r'column ([\w$]+)\.([\w$]+) does not exist', primary)
    if match is None:
        return position
    try:
        tokens = iter(t for t in lex_sql(sql, dialect='postgres') if t.start >= position - 1
                      and t.kind not in {'whitespace', 'comment'})
    except SqlError:
        return position
    qualifier, dot, field = (next(tokens, None) for _ in range(3))
    if not qualifier or qualifier.start != position - 1 or not dot or dot.text != '.' or not field:
        return position
    for token, expected in ((qualifier, match[1]), (field, match[2])):
        if token.kind == 'quoted_identifier':
            spelling = token.text[1:-1].replace('""', '"')
        elif token.kind == 'word':
            spelling = token.text.lower() if token.text.isascii() else token.text
        else:
            return position
        if spelling != expected:
            return position
    return field.start + 1


def _safe_error(exc: Exception, operation: str = "SQL execution", *, sql: str | None = None,
                position_offset: int = 0, source_start: int = 0, parsing=False, datasets: dict | None = None) -> EngineError:
    # sql is the exact native command, and only supplied for caller-owned text.
    import duckdb
    import psycopg

    if isinstance(exc, psycopg.Error):
        state = exc.sqlstate
        valid_state = isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state) is not None
        suffix = f" [SQLSTATE {state}]" if valid_state else ""
        raw_position = exc.diag.statement_position
        position = None
        if (sql is not None and isinstance(raw_position, str) and re.fullmatch(r'[0-9]{1,10}', raw_position)
                and position_offset < int(raw_position) <= min(len(sql) + 1, 2147483647)):
            native = int(raw_position)
            if state == '42703':
                native = _pg_column_position(sql, native, exc.diag.message_primary)
            position = source_start + native - position_offset
            suffix += f" at character {position} of the executed SQL"
        reason = state
        if state == '42601':
            primary = exc.diag.message_primary
            if isinstance(primary, str) and len(primary) <= 128 and primary in {
                'INSERT has more expressions than target columns', 'INSERT has more target columns than expressions',
                'each UNION query must have the same number of columns', 'VALUES lists must all be the same length',
            }:
                reason = '21000'
        message = _sql_error_message(reason, suffix) if valid_state and reason in _SQL_ERRORS else f"{operation} failed" + suffix
        return EngineError(message, sqlstate=state if valid_state and state is not None else "", position=position)
    if isinstance(exc, duckdb.Error):
        state = None
        message = ''
        raw = str(exc)
        fields = _duck_fields(raw)
        if isinstance(exc, duckdb.ParserException):
            state = "42601"
        elif isinstance(exc, duckdb.ConversionException):
            state = "22P02"
        elif isinstance(exc, duckdb.OutOfRangeException):
            state = "22003"
        elif isinstance(exc, duckdb.InterruptException):
            state = "57014"
        elif isinstance(exc, (duckdb.BinderException, duckdb.CatalogException, duckdb.ConstraintException,
                              duckdb.IOException, duckdb.TransactionException)):
            message = raw[:2048] if not fields else raw.partition(' Error: ')[0] + ' Error: ' + fields['exception_message'][:2048]
            state = next((code for pattern, code in _DUCK_ERROR_PATTERNS if pattern.match(message)), None)
        if state is not None:
            position = (_duck_position(sql, fields, state, parsing=parsing)
                        if sql is not None and fields and (parsing or datasets is not None) else None)
            if (position is None and state == '42703' and sql is not None and len(raw) <= 2048
                    and (not fields or datasets is None)):
                # Even after DDL, a relation-free bare projection cannot have
                # reached stored SQL. Never infer across a contradictory offset.
                position = _duck_projection_position(sql, message, datasets or {})
                if fields and position != _byte_position(sql, fields.get('position')):
                    position = None
            position = source_start + position - position_offset if position is not None and position > position_offset else None
            return EngineError(_sql_error_message(state), sqlstate=state, position=position)
    return EngineError(f"{operation} failed")


def add_postgres_source(source_id, *, host, port=5432, database, user, password,
                        schema="public", sslmode="prefer", display=None) -> DataSource:
    metadata = {}
    for key, value in (("host", host), ("database", database), ("user", user), ("schema", schema)):
        if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
            raise EngineError(f"A valid PostgreSQL {key} is required")
        metadata[key] = value.strip()
    if "://" in metadata["host"] or "," in metadata["host"]:
        raise EngineError("PostgreSQL host must be a single hostname or address")
    try:
        if isinstance(port, bool) or not isinstance(port, (int, str)):
            raise ValueError
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        raise EngineError("PostgreSQL port must be an integer from 1 to 65535") from None
    if sslmode not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}:
        raise EngineError("Unsupported PostgreSQL SSL mode")
    if not isinstance(password, str) or "\x00" in password:
        raise EngineError("A valid PostgreSQL password is required")
    if schema.lower().startswith("pg_") or schema.lower() == "information_schema":
        raise EngineError("Select a PostgreSQL user schema")
    metadata.update(port=str(port), sslmode=sslmode)
    con = None
    try:
        con = _PostgresConnection.connect(host=metadata["host"], port=port, dbname=metadata["database"],
                                          user=metadata["user"], password=password, sslmode=sslmode,
                                          connect_timeout=10, autocommit=True)
        with con.cursor() as cursor:
            cursor.execute("SELECT pg_catalog.has_schema_privilege(%s, 'USAGE')", (metadata["schema"],))
            privilege_row = cursor.fetchone()
            if privilege_row is None or not privilege_row[0]:
                raise EngineError("Selected PostgreSQL schema is unavailable")
            cursor.execute(pg_sql.SQL("SET search_path TO {}").format(pg_sql.Identifier(metadata["schema"])))
            cursor.execute("SHOW server_version")
            version_row = cursor.fetchone()
            assert version_row is not None
            version = str(version_row[0])
        def public(value):
            return value.replace(password, "[redacted]") if password else value
        source = DataSource(str(source_id), public(display or f"PostgreSQL · {metadata['database']}"),
                            public(f"PostgreSQL · {metadata['database']} · {metadata['schema']}"),
                            "postgres-live", "postgres", con=con, postgres=metadata,
                            default_schema=metadata["schema"], server_version=public(version))
        refresh_source_schema(source)
        return source
    except Exception as exc:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
        if isinstance(exc, EngineError):
            raise
        raise _safe_error(exc, "PostgreSQL connection") from None


# Catalog queries intentionally never count, sample, or scan user relations.
_PG_RELATION_KINDS = {"r": "table", "p": "partitioned table", "v": "view",
                      "m": "materialized view", "f": "foreign table"}
_PG_USER_NAMESPACE = """
(pg_catalog.left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema'
 OR n.oid = pg_catalog.pg_my_temp_schema())
"""
_PG_SCHEMA_USAGE = "pg_catalog.has_schema_privilege(n.oid, 'USAGE')"
# PostgreSQL may evaluate filters before catalog joins. Guard privilege
# functions that reject OIDs belonging to a different kind of pg_class row.
_PG_RELATION_ACCESS = f"""
{_PG_USER_NAMESPACE} AND {_PG_SCHEMA_USAGE}
AND CASE WHEN c.relkind IN ('r','p','v','m','f') THEN
        pg_catalog.has_table_privilege(c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR pg_catalog.has_any_column_privilege(c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')
    ELSE false END
"""
_PG_ROUTINE_ACCESS = f"""
(n.nspname = 'pg_catalog' OR {_PG_USER_NAMESPACE}) AND {_PG_SCHEMA_USAGE}
AND pg_catalog.has_function_privilege(p.oid, 'EXECUTE')
"""
_PG_SEQUENCE_ACCESS = f"""
{_PG_USER_NAMESPACE} AND {_PG_SCHEMA_USAGE}
AND CASE WHEN c.relkind = 'S' THEN pg_catalog.has_sequence_privilege(c.oid, 'USAGE,SELECT,UPDATE') ELSE false END
"""
_PG_COLLATION_ACCESS = f"""
(n.nspname = 'pg_catalog' OR {_PG_USER_NAMESPACE}) AND {_PG_SCHEMA_USAGE}
AND c.collencoding IN (-1, pg_catalog.pg_char_to_encoding(pg_catalog.current_setting('server_encoding')))
"""
_PG_TYPE_ACCESS = f"""
{_PG_USER_NAMESPACE} AND {_PG_SCHEMA_USAGE} AND pg_catalog.has_type_privilege(t.oid, 'USAGE')
AND (t.typtype = 'd' OR (t.typtype = 'c' AND c.relkind = 'c'))
"""

# A bound text value (not an identifier cast to name, which could truncate).
_PG_SCOPE = "(%(scope)s::text IS NULL OR n.nspname = %(scope)s::text)"
_PG_TABLE_GRANT = """CASE WHEN c.relkind IN ('r','p','v','m','f') THEN
    pg_catalog.has_table_privilege(c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    ELSE false END"""

_PG_COLUMNS = f"""
SELECT c.oid, n.nspname, c.relname, pg_catalog.obj_description(c.oid, 'pg_class'),
       a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod),
       pg_catalog.col_description(c.oid, a.attnum), c.relpersistence = 't',
       (SELECT pg_catalog.array_agg(e.enumlabel::text ORDER BY e.enumsortorder)
        FROM pg_catalog.pg_enum e
        WHERE e.enumtypid = CASE WHEN column_type.typtype = 'd' THEN column_type.typbasetype
                               WHEN column_type.typcategory = 'A' THEN
                                   CASE WHEN array_element.typtype = 'd' THEN array_element.typbasetype
                                        ELSE array_element.oid END
                               ELSE a.atttypid END), c.relkind, a.attnum,
       CASE WHEN column_type.typtype <> 'd' THEN a.atttypid END, a.atttypmod
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
    AND ({_PG_TABLE_GRANT} OR pg_catalog.has_column_privilege(c.oid, a.attnum, 'SELECT,INSERT,UPDATE,REFERENCES'))
LEFT JOIN pg_catalog.pg_type column_type ON column_type.oid = a.atttypid
LEFT JOIN pg_catalog.pg_type array_element ON array_element.oid = column_type.typelem
    AND column_type.typcategory = 'A'
WHERE c.relkind IN ('r','p','v','m','f') AND {_PG_RELATION_ACCESS}
AND {_PG_SCOPE}
ORDER BY n.nspname, c.relname, a.attnum
"""
_PG_FKS = f"""
SELECT k.conrelid, k.oid, ns.nspname, target.relname, src.attname, dst.attname
FROM pg_catalog.pg_constraint k
JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_class target ON target.oid = k.confrelid
JOIN pg_catalog.pg_namespace ns ON ns.oid = target.relnamespace
CROSS JOIN LATERAL unnest(k.conkey, k.confkey) WITH ORDINALITY AS pair(srcnum, dstnum, position)
JOIN pg_catalog.pg_attribute src ON src.attrelid = k.conrelid AND src.attnum = pair.srcnum
JOIN pg_catalog.pg_attribute dst ON dst.attrelid = k.confrelid AND dst.attnum = pair.dstnum
WHERE k.contype = 'f' AND {_PG_RELATION_ACCESS} AND {_PG_TABLE_GRANT} AND {_PG_SCOPE}
AND pg_catalog.has_schema_privilege(ns.oid, 'USAGE')
AND CASE WHEN target.relkind IN ('r','p','f') THEN
    pg_catalog.has_table_privilege(target.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    ELSE false END
ORDER BY k.conrelid, k.oid, pair.position
"""
_PG_PARTITIONS = f"""
SELECT edge.inhrelid, edge.inhparent
FROM pg_catalog.pg_inherits edge
JOIN pg_catalog.pg_class child ON child.oid = edge.inhrelid AND child.relispartition
JOIN pg_catalog.pg_class parent ON parent.oid = edge.inhparent AND parent.relkind = 'p'
JOIN pg_catalog.pg_namespace n ON n.oid = child.relnamespace
WHERE {_PG_SCOPE}
"""
_PG_INDEXES = f"""
SELECT i.indrelid, n.nspname, ix.relname, am.amname, i.indnkeyatts,
       i.indisunique, i.indisprimary, i.indisvalid AND i.indisready AND i.indislive,
       i.indpred IS NOT NULL, i.indimmediate,
       ARRAY(SELECT a.attname::text
             FROM pg_catalog.unnest(i.indkey) WITH ORDINALITY AS k(attnum, position)
             LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
             ORDER BY k.position)
FROM pg_catalog.pg_index i
JOIN pg_catalog.pg_class ix ON ix.oid = i.indexrelid
JOIN pg_catalog.pg_am am ON am.oid = ix.relam
JOIN pg_catalog.pg_class c ON c.oid = i.indrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE {_PG_RELATION_ACCESS} AND {_PG_TABLE_GRANT} AND {_PG_SCOPE}
ORDER BY n.nspname, c.relname, ix.relname
"""
_PG_SEQUENCES = f"""
SELECT n.nspname, c.relname, pg_catalog.format_type(s.seqtypid, NULL),
       pg_catalog.obj_description(c.oid, 'pg_class')
FROM pg_catalog.pg_sequence s
JOIN pg_catalog.pg_class c ON c.oid = s.seqrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE {_PG_SEQUENCE_ACCESS} AND {_PG_SCOPE}
ORDER BY n.nspname, c.relname
"""
_PG_EXTENSIONS = f"""
SELECT e.extname, e.extversion, n.nspname, pg_catalog.obj_description(e.oid, 'pg_extension')
FROM pg_catalog.pg_extension e
JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace
WHERE {_PG_SCHEMA_USAGE} AND {_PG_SCOPE}
ORDER BY e.extname
"""
_PG_COLLATIONS = f"""
SELECT DISTINCT ON (n.nspname, c.collname) n.nspname, c.collname, c.collprovider,
       pg_catalog.obj_description(c.oid, 'pg_collation')
FROM pg_catalog.pg_collation c
JOIN pg_catalog.pg_namespace n ON n.oid = c.collnamespace
WHERE {_PG_COLLATION_ACCESS} AND {_PG_SCOPE}
ORDER BY n.nspname, c.collname, c.collencoding DESC
"""
_PG_TYPES = f"""
SELECT n.nspname, t.typname, t.typtype, pg_catalog.format_type(t.typbasetype, t.typtypmod),
       t.typnotnull, pg_catalog.obj_description(t.oid, 'pg_type'),
       a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod),
       pg_catalog.col_description(c.oid, a.attnum)
FROM pg_catalog.pg_type t
JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
LEFT JOIN pg_catalog.pg_class c ON c.oid = t.typrelid
LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE {_PG_TYPE_ACCESS} AND {_PG_SCOPE}
ORDER BY n.nspname, t.typname, a.attnum
"""
_PG_COLLATION_PROVIDERS = {"b": "builtin", "c": "libc", "i": "icu", "d": "default"}

_PG_ROUTINES = f"""
SELECT n.nspname, p.proname, p.prokind, p.proretset,
       pg_catalog.pg_get_function_result(p.oid),
       pg_catalog.obj_description(p.oid, 'pg_proc'), p.provariadic <> 0,
       p.pronargdefaults,
       p.proargnames, p.proargmodes,
       ARRAY(SELECT pg_catalog.format_type(arg.type_oid, NULL)
             FROM pg_catalog.unnest(COALESCE(p.proallargtypes, p.proargtypes::oid[]))
                  WITH ORDINALITY AS arg(type_oid, position)
             ORDER BY arg.position),
       ARRAY(SELECT a.attname FROM pg_catalog.pg_attribute a
             WHERE a.attrelid = t.typrelid AND a.attnum > 0 AND NOT a.attisdropped
             ORDER BY a.attnum),
       ARRAY(SELECT pg_catalog.format_type(a.atttypid, a.atttypmod)
             FROM pg_catalog.pg_attribute a
             WHERE a.attrelid = t.typrelid AND a.attnum > 0 AND NOT a.attisdropped
             ORDER BY a.attnum),
       p.oid
FROM pg_catalog.pg_proc p
JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
JOIN pg_catalog.pg_type t ON t.oid = p.prorettype
WHERE {_PG_ROUTINE_ACCESS} AND {_PG_SCOPE}
ORDER BY n.nspname, p.proname, p.oid
"""


def _postgres_objects(cursor, params) -> tuple[CatalogObject, ...]:
    objects = []
    cursor.execute(_PG_SEQUENCES, params)
    objects.extend(CatalogObject(relation_name(schema, name), "sequence", dtype, doc or "")
                   for schema, name, dtype, doc in cursor)
    cursor.execute(_PG_EXTENSIONS, params)
    objects.extend(CatalogObject(relation_name(name), "extension", f"{version} · schema {quote_identifier(schema)}", doc or "")
                   for name, version, schema, doc in cursor)
    cursor.execute(_PG_COLLATIONS, params)
    objects.extend(CatalogObject(relation_name(schema, name), "collation", _PG_COLLATION_PROVIDERS.get(provider, str(provider)), doc or "")
                   for schema, name, provider, doc in cursor)
    cursor.execute(_PG_TYPES, params)
    types = {}
    for schema, name, kind, base, not_null, doc, column, dtype, column_doc in cursor:
        entry = types.setdefault(relation_name(schema, name), (kind, base, not_null, doc or "", []))
        if column is not None:
            entry[-1].append(ColumnDef(column, dtype, column_doc or ""))
    for name, (kind, base, not_null, doc, fields) in types.items():
        detail = base + (" NOT NULL" if not_null else "") if kind == "d" else ""
        objects.append(CatalogObject(name, "domain" if kind == "d" else "composite", detail, doc, tuple(fields)))
    return tuple(objects)


def _postgres_routines(cursor, params) -> tuple[RoutineDef, ...]:
    cursor.execute(_PG_ROUTINES, params)
    routines = []
    for (namespace, name, native_kind, returns_set, result, doc, variadic,
         defaults, names, modes, types, column_names, column_types, oid) in cursor:
        parameters, parameter_types, outputs = [], [], []
        for index, dtype in enumerate(types):
            mode = modes[index] if modes else "i"
            parameter_name = names[index] if names else ""
            if mode in {"o", "b", "t"} and parameter_name:
                outputs.append(ColumnDef(parameter_name, dtype))
            if mode in {"o", "t"}:
                continue
            prefix = "VARIADIC " if mode == "v" else "INOUT " if mode == "b" else ""
            named = quote_identifier(parameter_name) + " " if parameter_name else ""
            parameters.append(prefix + named + dtype)
            parameter_types.append(dtype)
        columns = tuple(outputs) or tuple(ColumnDef(name, dtype)
                                          for name, dtype in zip(column_names, column_types))
        kind = {"a": "aggregate", "w": "window", "p": "procedure"}.get(native_kind, "scalar")
        if kind == "scalar" and (returns_set or column_names or len(outputs) > 1):
            kind = "table"
        if kind == "aggregate" and not parameters:
            parameters.append("*")
        routines.append(RoutineDef(
            relation_name(namespace, name), tuple(parameters), result or "", doc or "",
            kind, bool(variadic), tuple(parameter_types), columns if kind == "table" else (),
            min_args=max(0, len(parameters) - defaults - int(variadic)),
            oid=oid,
        ))
    return tuple(routines)


def _duckdb_routines(con) -> tuple[RoutineDef, ...]:
    rows = con.execute("""
        SELECT CASE WHEN database_name IN ('system', 'temp', current_database())
                    THEN NULL ELSE database_name END,
               schema_name, function_name, function_type, description,
               return_type, parameters, parameter_types, varargs
        FROM duckdb_functions()
        WHERE function_type IN ('scalar', 'aggregate', 'window', 'table', 'macro', 'table_macro')
        ORDER BY database_name, schema_name, function_name, function_oid
    """).fetchall()
    routines = []
    for database, namespace, name, native_kind, doc, result, names, types, varargs in rows:
        names = names or ()
        parameter_types = [types[index] or "" if types and index < len(types) else ""
                           for index in range(len(names))]
        parameters = [f"{name} {dtype}".strip() for name, dtype in zip(names, parameter_types)]
        if varargs:
            parameters.append(f"VARIADIC {varargs}")
            parameter_types.append(varargs)
        kind = {"macro": "scalar", "table_macro": "table"}.get(native_kind, str(native_kind))
        parts = (database, namespace, name) if database else (namespace, name)
        # duckdb_functions exposes arguments, not table output schemas. Never
        # bind or execute user routines to guess their result columns.
        routines.append(RoutineDef(relation_name(*parts), tuple(parameters), result or "",
                                   doc or "", kind, bool(varargs), tuple(parameter_types),
                                   min_args=len(names) if native_kind in {"scalar", "aggregate", "window"} else None))
    return tuple(routines)


def refresh_source_schema(source: DataSource, *, namespace: str | None = None) -> None:
    with source._lock:
        if namespace is not None and (source.kind != 'postgres-live' or source.con is None
                                      or not isinstance(namespace, str) or not namespace or '\x00' in namespace):
            raise EngineError('Select a schema on a live PostgreSQL connection')
        source._pg_origin_catalog = None
        source.pg_visibility = PgVisibility()
        if source.kind == 'postgres-live':
            source._pg_transient_catalog = True
        if source.con is None:
            source.datasets, source.routines, source.objects = {}, (), ()
            return
        try:
            datasets = {}
            routines, objects = (), ()
            origin_index = None
            visibility = PgVisibility()
            in_transaction = False
            role = login = None
            if source.kind == "d1-live":
                with source.con.operation() as operation:
                    datasets = source.con.schema(operation)
                source.datasets, source.routines, source.objects = datasets, routines, objects
                return
            if source.kind == "postgres-live":
                by_oid = {}
                names_by_oid = {}
                origin_index = {}
                in_transaction = transaction_open(source)
                params = {'scope': namespace}
                # A savepoint inside an existing transaction isolates discovery
                # failures without committing or rolling back the user's work.
                with source.con.transaction(force_rollback=True), source.con.cursor() as cursor:
                    cursor.execute("SELECT pg_catalog.current_schemas(true), pg_catalog.current_setting('search_path'), "
                                   "current_user, session_user")
                    path, setting, role, login = cursor.fetchone()
                    # Avoid resolving catalog operators/casts through writable schemas.
                    cursor.execute("SET LOCAL search_path TO pg_catalog, pg_temp")
                    if namespace is not None:
                        cursor.execute(f"SELECT 1 FROM pg_catalog.pg_namespace n WHERE {_PG_SCOPE} "
                                       f"AND {_PG_USER_NAMESPACE} AND {_PG_SCHEMA_USAGE}", params)
                        if cursor.fetchone() is None:
                            raise EngineError('Selected PostgreSQL user schema is unavailable')
                    cursor.execute(_PG_COLUMNS, params)
                    for (oid, relation_schema, name, doc, column, dtype, column_doc, temporary, enum_values,
                         kind, attnum, type_oid, type_mod) in cursor:
                        key = relation_name(relation_schema, name)
                        item = datasets.setdefault(key, {"columns": [], "doc": doc or "", "rows": None,
                                                          "foreign_keys": [], "temp": bool(temporary),
                                                          "kind": _PG_RELATION_KINDS[kind], "indexes": [], "pg_fields": []})
                        if column is not None:
                            item["columns"].append(ColumnDef(column, dtype, column_doc or "",
                                                             tuple(enum_values) if enum_values is not None else None))
                            # RowDescription reports a domain's base type; compare its identity, not its wire type.
                            item["pg_fields"].append((oid, attnum, type_oid, type_mod))
                            origin_index[oid, attnum] = (key, column)
                        by_oid[oid] = item
                        names_by_oid[oid] = key
                    cursor.execute(_PG_FKS, params)
                    keys = {}
                    for oid, constraint, target_schema, target, column, target_column in cursor:
                        if oid not in by_oid:
                            continue
                        entry = keys.setdefault((oid, constraint), (relation_name(target_schema, target), [], []))
                        entry[1].append(column)
                        entry[2].append(target_column)
                    for (oid, _), (target, columns, target_columns) in keys.items():
                        by_oid[oid]["foreign_keys"].append(ForeignKey(tuple(columns), target, tuple(target_columns)))
                    cursor.execute(_PG_PARTITIONS, params)
                    for child, parent in cursor:
                        if child in by_oid and parent in by_oid:
                            by_oid[child]["partition_parent"] = names_by_oid[parent]
                    cursor.execute(_PG_INDEXES, params)
                    for oid, ix_schema, name, method, key_count, unique, primary, valid, partial, immediate, columns in cursor:
                        if oid in by_oid:
                            by_oid[oid]["indexes"].append(IndexDef(
                                relation_name(ix_schema, name), method, tuple(columns[:key_count]),
                                tuple(columns[key_count:]), unique, primary, valid, partial, immediate,
                            ))
                    routines = _postgres_routines(cursor, params)
                    objects = _postgres_objects(cursor, params)
                    cursor.execute("SELECT pg_catalog.set_config('search_path', %s, true)", (setting,))
                    # Compare catalog attribute counts, not row counts. Column-only grants can
                    # expose a subset; an actually empty table is distinct from a partial one.
                    cursor.execute("""
                        SELECT id, pg_catalog.pg_table_is_visible(id),
                               (SELECT pg_catalog.count(*) FROM pg_catalog.pg_attribute a
                                WHERE a.attrelid OPERATOR(pg_catalog.=) t.id
                                  AND a.attnum OPERATOR(pg_catalog.>) 0 AND NOT a.attisdropped)
                        FROM pg_catalog.unnest(%s::pg_catalog.oid[]) AS t(id)
                    """, (list(by_oid),))
                    bare, complete = set(), set()
                    for oid, visible, column_count in cursor:
                        name = names_by_oid[oid]
                        if visible:
                            bare.add(name)
                        if len(by_oid[oid]['columns']) == column_count:
                            complete.add(name)
                    visibility = PgVisibility(tuple(path), frozenset(bare), source.con.info.dbname, frozenset(complete))
            elif source.kind == "parquet":
                rows = source.con.execute("""
                    SELECT table_catalog, table_schema, table_name, column_name, data_type
                    FROM information_schema.columns
                    WHERE table_catalog = current_database() OR table_catalog = 'temp'
                    ORDER BY table_catalog, table_schema, table_name, ordinal_position
                """).fetchall()
                temporary = {(schema.casefold(), name.casefold()) for catalog, schema, name, _, _ in rows
                             if catalog == "temp"}
                for catalog, schema, name, column, dtype in rows:
                    # When shadowed, a two-part name can resolve to the wrong
                    # catalog. Both explorer entries must be directly usable SQL.
                    if (schema.casefold(), name.casefold()) in temporary:
                        key = relation_name(catalog, schema, name)
                    else:
                        key = "data" if schema == "main" and name == "data" else relation_name(schema, name)
                    item = datasets.setdefault(key, {"columns": [], "doc": "", "rows": None,
                                                     "foreign_keys": [], "temp": catalog == "temp"})
                    item["columns"].append(ColumnDef(column, dtype))
                routines = _duckdb_routines(source.con)
            else:
                raise EngineError("Source is disconnected")
            for item in datasets.values():
                item["columns"] = tuple(item["columns"])
                item["foreign_keys"] = tuple(item["foreign_keys"])
                if "indexes" in item:
                    item["indexes"] = tuple(item["indexes"])
                    item["pg_fields"] = tuple(item["pg_fields"])
            source.datasets, source.routines, source.objects = datasets, routines, objects
            if source.kind == 'postgres-live':
                source.pg_visibility = visibility
                source.catalog_namespace = namespace
                source._pg_transient_catalog = (in_transaction or namespace is not None or role != login
                                                or login != source.con.info.user)
            if origin_index is not None:
                source._pg_origin_catalog = (source.con, datasets, origin_index)
        except EngineError:
            raise
        except Exception as exc:
            raise _safe_error(exc, "Schema discovery") from None


def _postgres_disconnected(con, exc=None) -> bool:
    """Distinguish a lost session from server errors on a working session."""
    import psycopg
    from psycopg.pq import TransactionStatus

    if con.closed or con.info.transaction_status == TransactionStatus.UNKNOWN:
        return True
    if isinstance(exc, psycopg.Error):
        state = exc.sqlstate or ""
        # LOCK/statement timeouts and user cancellation are statement errors,
        # not transport timeouts. Never match localized driver message text.
        if state:
            # SQL can explicitly RAISE an arbitrary SQLSTATE at ERROR severity
            # without terminating the connection (including in a user txn).
            return (exc.diag.severity_nonlocalized != "ERROR"
                    and (state.startswith("08") or state in _TERMINATED))
        return isinstance(exc, psycopg.OperationalError)
    return isinstance(exc, (ConnectionError, TimeoutError))


def _discard_connection(source: DataSource) -> None:
    """Retire an unusable handle under the source lock. Do not cancel or retry."""
    con, source.con = source.con, None
    source._transaction = False
    source._pg_origin_catalog = None
    source.pg_visibility = PgVisibility()
    if con is not None:
        try:
            con.close()
        except Exception:
            pass  # Already unusable; never expose driver close diagnostics.


def preflight_source(source: DataSource) -> bool:
    """Worker-only liveness check BEFORE dispatch. False permits reconnect."""
    if source.kind != "postgres-live":
        return source.con is not None and not getattr(source.con, "closed", False)

    from psycopg import errors, generators
    from psycopg.pq import ExecStatus, TransactionStatus

    if not source._lock.acquire(blocking=False):
        raise EngineError("PostgreSQL connection is busy; nothing was executed")
    try:
        con = source.con
        if con is None:
            return False
        if _postgres_disconnected(con):
            lost_transaction = source._transaction
            _discard_connection(source)
            if lost_transaction:
                raise EngineError("PostgreSQL connection lost during your transaction; this submission was not executed")
            return False
        status = con.info.transaction_status
        if status in (TransactionStatus.INTRANS, TransactionStatus.INERROR):
            # Even SELECT 1 (or a cancelled probe) can change an open
            # transaction. Let the user's own SQL run exactly once instead.
            source._transaction = True
            return True
        if status != TransactionStatus.IDLE:
            raise EngineError("PostgreSQL connection is busy; nothing was executed")
        source._transaction = False
        try:
            # Empty simple-query round trip, no relation/function lookup or
            # result rows. Use libpq's nonblocking path with a client-side
            # deadline: a server-side timeout cannot bound a broken socket.
            con.pgconn.send_query(b"")
            results = con.wait(generators.execute(con.pgconn), timeout=_RUN_PROBE_SECONDS)
            if results and results[0].status == ExecStatus.FATAL_ERROR:
                raise errors.error_from_result(results[0])
        except Exception as exc:
            if _postgres_disconnected(con, exc):
                _discard_connection(source)
                if isinstance(exc, errors.Error) and exc.sqlstate in _TRANSACTION_TIMEOUTS:
                    raise EngineError("PostgreSQL transaction timed out; this submission was not executed") from None
                return False
            if con.info.transaction_status == TransactionStatus.ACTIVE:
                _discard_connection(source)  # Probe interrupted before ReadyForQuery.
            raise _safe_error(exc, "PostgreSQL health check") from None
        if len(results) != 1 or results[0].status != ExecStatus.EMPTY_QUERY:
            _discard_connection(source)
            raise EngineError("Unexpected PostgreSQL health check response; nothing was executed")
        return True
    finally:
        source._lock.release()


def transaction_open(source: DataSource) -> bool:
    con = source.con
    if con is None:
        return False
    if source.kind == "postgres-live":
        from psycopg.pq import TransactionStatus
        return con.info.transaction_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR, TransactionStatus.ACTIVE)
    if source.kind == "d1-live":
        return False
    return source._transaction


def cancel_source(source: DataSource) -> None:
    con = source.con
    if con is None:
        return
    try:
        if source.kind == "postgres-live":
            # Cancellation must not wait on the execution lock.
            con.cancel_safe(timeout=2.0)
        elif source.kind == "parquet":
            con.interrupt()
        elif source.kind == "d1-live":
            con.cancel()
    except Exception:
        # A concurrent close/completion is harmless; no driver text is exposed.
        pass


def close_source(source: DataSource) -> None:
    cancel_source(source)
    with source._lock:
        con, source.con = source.con, None
        source._transaction = False
        source._pg_origin_catalog = None
        source.pg_visibility = PgVisibility()
        if con is not None:
            try:
                con.close()
            except Exception as exc:
                raise _safe_error(exc, "Connection close") from None
