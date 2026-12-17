"""Bounded native execution, guarded result pages and explicit native runs."""
from __future__ import annotations

import json
import math
import threading
from contextlib import nullcontext
from time import perf_counter
from uuid import uuid4

import psycopg
from datapug.export import ExportError, ResultWriter

from datapug.sql import PgVisibility, SqlError, cte_declarations, lex_sql, quote_identifier, relation_name, relation_parts, statement_spans

from .datasources import (
    DataSource, EngineError, _discard_connection, _postgres_disconnected, _safe_error,
    cancel_source, transaction_open,
)

_DEFAULT_ROWS = 10000
_PLAN_CHARS = 64000
_PG_CANCEL_GRACE = 2.0  # Allow a responsive server to acknowledge cancellation and release its transaction.
# Standalone SET is already excluded by _QUERY_WORDS. Within a query SET
# also names the generated column of a recursive CTE's SEARCH/CYCLE clause;
# UPDATE/MERGE and other writes remain prohibited independently.
_WRITE_WORDS = frozenset("INSERT UPDATE DELETE MERGE INTO CREATE ALTER DROP TRUNCATE COPY CALL DO EXECUTE PREPARE GRANT REVOKE VACUUM ANALYZE REFRESH LOCK RESET".split())
_QUERY_WORDS = frozenset(("SELECT", "WITH", "VALUES", "TABLE"))
_DML_WORDS = frozenset(("INSERT", "UPDATE", "DELETE", "MERGE"))
_PG_QUERY_MUTATING_WORDS = _DML_WORDS | {"INTO"}
_LOCK_CLAUSES = (["UPDATE"], ["NO", "KEY", "UPDATE"], ["SHARE"], ["KEY", "SHARE"])
_NATIVE_VALUE_WORDS = _QUERY_WORDS | {"INSERT"}
_DUCK_EXTERNAL = frozenset(("COPY", "EXPORT", "IMPORT", "ATTACH", "DETACH", "LOAD", "INSTALL", "EXTENSION", "PREPARE", "EXECUTE", "CALL"))
_UNSAFE_FUNCTIONS = frozenset(("set_config", "nextval", "setval", "pg_notify", "pg_stat_file", "pg_file_rename", "pg_file_unlink", "pg_file_write", "pg_promote", "http", "system", "shell", "exec"))
_UNSAFE_PREFIXES = ("lo_", "dblink", "http_", "pg_read_", "pg_write_", "pg_ls_", "pg_advisory_", "pg_try_advisory_", "pg_log_", "pg_logical_", "pg_replication_", "pg_create_", "pg_drop_", "pg_backup_", "pg_wal_", "pg_stat_reset", "pg_reload_", "pg_rotate_", "pg_terminate_", "pg_cancel_", "pg_switch_")
_CATALOG_COMMANDS = frozenset("CREATE ALTER DROP COMMENT GRANT REVOKE SECURITY DO CALL COMMIT END ROLLBACK ABORT".split())


def _row_limit(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EngineError("Row limit must be a nonnegative integer")
    return value or _DEFAULT_ROWS


def _read_functions(tokens):
    """Check explicit calls and collect their names for the native volatility check."""
    names = set()
    declarations = {name for name, _ in cte_declarations(tokens)}
    for index, token in enumerate(tokens):
        if token.kind not in {"word", "quoted_identifier"}:
            continue
        name = token.text[1:-1].replace('""', '"') if token.kind == "quoted_identifier" else token.text.lower()
        following = tokens[index + 1].text if index + 1 < len(tokens) else ""
        if name.lower() == "u" and following == "&":
            raise EngineError("Escaped Unicode identifiers are not accepted by read-only tools")
        if following == "(" and index not in declarations:
            if name.lower() in _UNSAFE_FUNCTIONS or name.lower().startswith(_UNSAFE_PREFIXES):
                raise EngineError("Read-only tools cannot call file, network, session-control or mutation functions")
            names.add(name)
    return names


def _has_row_lock(words):
    return any(words[i + 1:i + 1 + len(clause)] == clause
               for i, word in enumerate(words) if word == "FOR" for clause in _LOCK_CLAUSES)


def _page_read_by_default(words):
    # Routing only, not a read-only proof. The chosen read still goes through
    # the engine guard; a rejected read is never retried as native SQL.
    if not words or words[0] not in _QUERY_WORDS:
        return False
    if "INTO" in words or (words[0] == "WITH" and _DML_WORDS.intersection(words)):
        return False  # SELECT INTO or a modifying CTE/terminal DML.
    return not _has_row_lock(words)


def _observable_native_read(words):
    """Classify successful native results for completion, not for query guards."""
    if not words or words[0] not in _QUERY_WORDS or "INTO" in words:
        return False
    if "WITH" not in words:
        return True
    for i, word in enumerate(words):
        if word in _DML_WORDS:
            if word == "UPDATE" and (words[i - 1:i] == ["FOR"]
                                     or words[max(0, i - 3):i] == ["FOR", "NO", "KEY"]):
                continue  # A row lock, not a modifying CTE.
            return False
    return True


def _observable_insert_returning(tokens):
    # Only plain INSERT, not a CTE, upsert or an INSERT OR REPLACE variant.
    if [token.text.upper() for token in tokens[:2]] != ["INSERT", "INTO"]:
        return False
    depth = 0
    returning = False
    for i in range(2, len(tokens)):
        token = tokens[i]
        text = token.text.upper()
        if token.kind == "word":
            if text in _DML_WORDS or text == "CONFLICT":
                return False
            if text == "RETURNING" and depth == 0:
                returning = True
        if returning:
            # OLD can denote a previous row even when quoted, parenthesized,
            # expanded with .*, or renamed by RETURNING WITH (OLD AS ...).
            if text in {"OLD", '"OLD"'} or token.kind == "parameter":
                return False
            # Do not try to decode PostgreSQL U&"..." identifiers as aliases.
            if text == "U" and i + 1 < len(tokens) and tokens[i + 1].text == "&":
                return False
        if text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
    return returning


def _pg_catalog_change(first, words, tokens):
    if first in _CATALOG_COMMANDS or first in {"REINDEX", "DISCARD", "EXECUTE"} or words[:2] == ['PREPARE', 'TRANSACTION']:
        return True
    if first in {'SET', 'RESET'}:
        return any(t.kind in {'word', 'quoted_identifier'} and t.text.strip('"').lower() in
                   {'search_path', 'schema', 'role', 'authorization', 'all'} for t in tokens)
    if any(t.text == '(' and i and tokens[i - 1].kind in {'word', 'quoted_identifier'}
           and tokens[i - 1].text.strip('"').lower() == 'set_config' for i, t in enumerate(tokens)):
        return True
    if first not in {"SELECT", "WITH"} or "INTO" not in words:
        return False
    # Only the outer SELECT can create a table. An INSERT INTO in a CTE (or
    # following WITH) does not change the catalog.
    depth = 0
    selecting = False
    for token in tokens:
        if token.text == "(":
            depth += 1
        elif token.text == ")":
            depth -= 1
        elif not depth and token.kind == "word":
            word = token.text.upper()
            if word == "INTO":
                return selecting
            if word in _DML_WORDS:
                return False
            selecting = selecting or word == "SELECT"
    return False


def _pg_previewable(con, words, tokens):
    # DECLARE cannot run DML/SELECT INTO. Run locking queries and explicit
    # volatile calls as the original command rather than through a portal.
    if not words or words[0] not in _QUERY_WORDS or _has_row_lock(words) or _PG_QUERY_MUTATING_WORDS.intersection(words):
        return False
    try:
        names = _read_functions(tokens)
    except EngineError:
        return False
    if names:
        # Check all overloads conservatively. No extra round trip for plain scans.
        with con.cursor() as cursor:
            cursor.execute("SELECT EXISTS (SELECT FROM pg_catalog.pg_proc "
                           "WHERE proname = ANY(%s::name[]) AND provolatile = 'v')", (list(names),))
            if cursor.fetchone()[0]:
                return False
    return True


def _pg_fetch_page(cursor, sql, cap, offset, *, exhaust, submit):
    """Keep only the preview PGresult; native runs must still finish the query."""
    from psycopg.pq import TransactionStatus

    # Only generated identifiers and validated integers enter the control SQL.
    # Owning the prefix lets us map DECLARE diagnostics back to the user's text.
    name = f"datapug_{uuid4().hex}"
    prefix = f"DECLARE {name} NO SCROLL CURSOR WITHOUT HOLD FOR "
    submit(cursor.execute, sql, prefix=prefix, prepare=False)
    with cursor.connection.cursor() as control:
        try:
            if offset:
                control.execute(f"MOVE FORWARD {offset} FROM {name}")
            cursor.execute(f"FETCH FORWARD {cap + 1} FROM {name}")
            if exhaust and cursor.rowcount > cap:
                # A view or operator can perform writes per row. Evaluate the
                # tail (including errors) without transferring it to the client.
                control.execute(f"MOVE FORWARD ALL FROM {name}")
        finally:
            # An aborted transaction releases its portals on rollback. Never
            # mask the error or roll back a transaction owned by the caller.
            if cursor.connection.info.transaction_status == TransactionStatus.INTRANS:
                control.execute(f"CLOSE {name}")


def _pg_types(con, description):
    dtypes = []
    for column in description:
        info = con.adapters.types.get(column.type_code)
        dtypes.append(info.name if info is not None else str(column.type_code))
    return dtypes


def _pg_result(con, sql, cap, *, server_cursor, readonly, offset, submit):
    with con.cursor() as cursor:
        if server_cursor:
            _pg_fetch_page(cursor, sql, cap, offset, exhaust=not readonly, submit=submit)
        else:
            submit(cursor.execute, sql, prepare=False)
        status = cursor.statusmessage or "OK"
        if cursor.description:
            columns = [column.name for column in cursor.description]
            result = cursor.pgresult
            fields = tuple((result.ftable(i), result.ftablecol(i), result.ftype(i), result.fmod(i))
                           for i in range(len(columns))) if result is not None else ()
            dtypes = _pg_types(con, cursor.description)
            try:
                buffered = cursor.fetchmany(cap + 1)
            except Exception:
                # A regular cursor already owns the complete PGresult. A local
                # loader failure cannot undo the acknowledged command.
                if server_cursor or status.partition(" ")[0] not in _DML_WORDS:
                    raise
                return ([], [], [], max(0, cursor.rowcount), status, (),
                        "Preview unavailable: PostgreSQL acknowledged the write, but its returned values could not be displayed.")
            total = len(buffered)
            rows = [list(row) for row in buffered[:cap]]
        else:
            columns, dtypes, rows = [], [], []
            fields = ()
            total = max(0, cursor.rowcount)
        return columns, dtypes, rows, total, status, fields, ""


def _pg_explain(con, sql, submit, *, verbose):
    from psycopg.types.string import TextLoader

    # EXPLAIN is not valid in DECLARE CURSOR. libpq buffers this single JSON
    # cell; bound it before JSON decoding and never publish a partial plan tree.
    with con.cursor() as cursor:
        cursor.adapters.register_loader("json", TextLoader)
        prefix = "EXPLAIN (FORMAT JSON, ANALYZE FALSE, VERBOSE TRUE) " if verbose else "EXPLAIN (FORMAT JSON, ANALYZE FALSE) "
        submit(cursor.execute, sql, prefix=prefix, prepare=False)
        text = cursor.fetchone()[0]
    truncated = len(text) > _PLAN_CHARS
    return {"plan": None if truncated else json.loads(text), "raw_json": None if truncated else text,
            "truncated": truncated, "plan_limit": _PLAN_CHARS}


def _duck_result(con, sql, cap, statement_type, offset, submit):
    # DuckDB streams normal SELECTs. For a requested later page, skip rows in
    # the native relation rather than materializing the prefix in Python.
    cursor = submit(con.sql, sql).limit(cap + 1, offset) if offset else submit(con.execute, sql)
    description = cursor.description
    if description:
        buffered = cursor.fetchmany(cap + 1)
        return ([column[0] for column in description], [str(column[1]) for column in description],
                [list(row) for row in buffered[:cap]], len(buffered), statement_type)
    return [], [], [], 0, statement_type


def _export_cursor(cursor, writer: ResultWriter, batch_size, expired, pg=None):
    description = cursor.description
    dtypes = _pg_types(pg, description) if pg is not None else [str(column[1]) for column in description]
    writer.start([column[0] for column in description], dtypes)
    count = 0
    while not expired.is_set():
        rows = cursor.fetchmany(batch_size)
        if not rows:
            return count
        writer.writerows(rows)
        count += len(rows)
    raise EngineError("Query deadline exceeded")


def execute_sql(source: DataSource, sql: str, *, max_rows=10000, readonly=False, timeout=30.0,
                offset=0, page_reads=False) -> dict:
    """Execute one statement with a visible ``max_rows + 1`` lower-bound count.

    ``total`` is an exact count only when the result was exhausted; when rows are
    truncated it is the observed lower bound (displayed rows + one). Non-result
    PostgreSQL statements report the driver's affected-row count. A zero preview
    limit means the default 10,000-row cap, never an unbounded allocation.
    An offset requests a fresh read-only page; totals are relative to that page.
    Eligible PostgreSQL reads use a short-lived server cursor. Only guarded
    reads may skip the unfetched tail; native execution finishes on the server.
    ``page_reads`` selects guarded paging for reads while preserving native
    writes and caller-owned transactions. ``readonly`` always requires a read.
    Results report the applied guard in ``readonly`` and whether the rows are
    eligible for value observation in ``can_observe_values``. PostgreSQL also
    reports per-column ``origins`` from its live catalog and result metadata.

    Read-only PostgreSQL transactions are database protection, not a sandbox for
    privileged server extensions or arbitrary side effects of installed functions.
    DuckDB permits only native SELECT statements for read-only execution and has
    permanently locked external access limited to the original local Parquet file.
    D1 buffers a bounded (50 MB) HTTP response, which can exceed the visible cap;
    native SQL is unchanged. Paged D1 reads inspect remote EXPLAIN opcodes and
    then use an outer LIMIT, not a connection-local read-only transaction. This
    does not bound scan cost. Cancellation/deadlines cannot roll back remote work.
    """
    return _execute_statement(source, sql, max_rows=max_rows, readonly=readonly, timeout=timeout,
                              offset=offset, page_reads=page_reads)


def export_query(source: DataSource, sql: str, writer: ResultWriter, *, d1_page_size=1000, timeout=30.0) -> int:
    """Stream a guarded read from row one; return the number of data rows."""
    if source.kind == "d1-live":
        # HTTP has no cursor. Keep the original response bound and reapply the
        # read-only EXPLAIN guard on every page, including the first.
        offset = 0
        columns = None
        while True:
            page = execute_sql(source, sql, readonly=True, max_rows=d1_page_size, offset=offset, timeout=timeout)
            if columns is None:
                columns = page["columns"]
                writer.start(columns, page["dtypes"])
            elif columns != page["columns"]:
                raise EngineError("Result columns changed during export; run the query again")
            rows = page["rows"]
            writer.writerows(rows)
            offset += len(rows)
            if page["total"] <= len(rows):
                return offset
    result = _execute_statement(source, sql, readonly=True, max_rows=1024, timeout=timeout, export_writer=writer)
    return result["total"]


def prepare_sql(source: DataSource, sql: str, *, timeout=30.0) -> None:
    """Plan one read-only query on its native engine without running the query."""
    _execute_statement(source, sql, max_rows=1, readonly=True, timeout=timeout, prepare_only=True)


def explain_sql(source: DataSource, sql: str, *, timeout=30.0, verbose=False) -> dict:
    """Return a bounded PostgreSQL JSON estimate, never EXPLAIN ANALYZE.

    Planning can evaluate immutable functions; the ordinary read-only guards
    still apply. This is not an execution check or a privileged-function sandbox.
    """
    if source.kind != "postgres-live":
        raise EngineError("Query plans are available only for connected PostgreSQL sources")
    return _execute_statement(source, sql, max_rows=1, readonly=True, timeout=timeout, explain=True, verbose=verbose)


def _execute_statement(source, sql, *, max_rows, readonly, timeout, explain=False, verbose=False, prepare_only=False,
                       offset=0, page_reads=False, export_writer=None):
    cap = _row_limit(max_rows)
    if type(offset) is not int or not 0 <= offset <= 2**63 - 1 or (offset and not readonly):
        raise EngineError("Page offset must be a nonnegative integer and is only supported for read-only queries")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise EngineError("Query timeout must be a positive finite number")
    if not isinstance(sql, str):
        raise EngineError("SQL must be text")
    if explain:
        if len(sql) > 64000:
            raise EngineError("Supply a query of at most 64,000 characters")
        timeout = min(timeout, 30.0)
    try:
        lexed = lex_sql(sql, dialect=source.dialect)
        spans = tuple(statement_spans(lexed, dialect=source.dialect))
        tokens = [t for t in lexed if t.kind not in {"whitespace", "comment"}]
        words = [t.text.upper() for t in tokens if t.kind == "word"]
    except SqlError as exc:
        position = exc.span[0] + 1 if exc.span is not None else None
        raise EngineError("SQL contains an unterminated literal or comment. Hint: Check matching quotes and close any block comment.",
                          position=position) from None
    if len(spans) != 1:
        raise EngineError("Execute exactly one SQL statement at a time")
    if source.kind == "d1-live":
        from .d1api import execute_d1
        readonly = readonly or (page_reads and _page_read_by_default(words))
        start, end = lexed[spans[0].start].start, lexed[spans[0].stop - 1].end
        return execute_d1(source, sql, start, end, cap=cap, readonly=readonly, timeout=timeout,
                          prepare_only=prepare_only, offset=offset, tokens=tokens, words=words)
    first = words[0] if words else ""
    with source._lock:
        if source.con is None or source.kind not in {"postgres-live", "parquet"}:
            raise EngineError("Source is disconnected")
        if source.kind == "postgres-live" and _postgres_disconnected(source.con):
            lost = " Your transaction is no longer available." if source._transaction else ""
            _discard_connection(source)
            raise EngineError("PostgreSQL connection lost; this statement was not sent." + lost)
        user_transaction = transaction_open(source)
        if readonly and user_transaction:
            raise EngineError("Read-only tools cannot run inside your open transaction")
        if page_reads and not user_transaction and source.kind == "postgres-live":
            readonly = readonly or _page_read_by_default(words)
        started = perf_counter()
        pg = source.con if source.kind == "postgres-live" else None
        if pg is not None:
            pg.wait_deadline = started + timeout + _PG_CANCEL_GRACE
        expired = threading.Event()
        def interrupt():
            expired.set()
            # Older libpq's cancel_safe falls back to a blocking cancel. The
            # hard driver deadline still retires a silent connection there.
            if pg is None or psycopg.capabilities.has_cancel_safe():
                cancel_source(source)
        timer = threading.Timer(float(timeout), interrupt)
        timer.daemon = True
        own_transaction = False
        disconnected = False
        statement_type = first
        # Retain the identity of the failing command until transaction cleanup and
        # timeout/disconnect handling finish. Control-command errors have no editor position.
        failed_command: tuple[Exception, str, int, int, bool] | None = None

        def submit(method, text, *, prefix="", parsing=False, **kwargs):
            nonlocal failed_command
            start = 0
            if prefix:
                # Empty statements before the query are legal on their own,
                # but would terminate our DECLARE or EXPLAIN prematurely.
                start = lexed[spans[0].start].start
                native = prefix + text[start:lexed[spans[0].stop - 1].end]
            else:
                native = text
            try:
                return method(native, **kwargs)
            except Exception as exc:
                failed_command = (exc, native, len(prefix), start, parsing)
                raise

        timer.start()
        try:
            if source.kind == "parquet":
                statements_native = submit(source.con.extract_statements, sql, parsing=True)
                if len(statements_native) != 1:
                    raise EngineError("Execute exactly one SQL statement at a time")
                statement_type = statements_native[0].type.name
                if statement_type in _DUCK_EXTERNAL or first in _DUCK_EXTERNAL:
                    raise EngineError("External writes, attachments, extensions and prepared execution are disabled for Parquet sources")
                if page_reads and not user_transaction and statement_type == "SELECT":
                    readonly = True
                if readonly and statement_type != "SELECT":
                    raise EngineError("Read-only tools accept a single SELECT query only")
                if statement_type not in {'SELECT', 'INSERT', 'UPDATE', 'DELETE', 'MERGE_INTO', 'TRANSACTION'}:
                    # DDL, search-path changes, etc. can inject stored SQL whose
                    # DuckDB binder positions are indistinguishable from ours.
                    source._duck_original_bindings = False
            elif readonly and (first not in _QUERY_WORDS or _PG_QUERY_MUTATING_WORDS.intersection(words)):
                # PostgreSQL READ ONLY allows writes to temporary tables. This
                # additional lexical prohibition closes explicit temp DML/INTO;
                # the server transaction remains the authority for nested writes.
                raise EngineError("Read-only tools accept a single non-mutating query only")
            if readonly and source.kind == "postgres-live":
                _read_functions(tokens)
            if readonly:
                if source.kind == "postgres-live":
                    with source.con.cursor() as cursor:
                        cursor.execute("BEGIN READ ONLY")
                        own_transaction = True
                        # The workspace budget may tighten, but never relax, a role's existing deadline.
                        cursor.execute("SELECT pg_catalog.set_config('statement_timeout', LEAST(%s::bigint, "
                                       "NULLIF((EXTRACT(EPOCH FROM pg_catalog.current_setting('statement_timeout')"
                                       "::pg_catalog.interval) * 1000)::bigint, 0))::text, true)",
                                       (max(1, math.ceil(timeout * 1000)),))
                else:
                    source.con.execute("BEGIN TRANSACTION READ ONLY")
                    own_transaction = True
                    source._transaction = True
            if prepare_only or explain:
                if explain:
                    result = _pg_explain(source.con, sql, submit, verbose=verbose)
                else:
                    # Fixed EXPLAIN, never caller-supplied options or ANALYZE.
                    if source.kind == "postgres-live":
                        with source.con.cursor() as cursor:
                            submit(cursor.execute, sql, prefix="EXPLAIN (ANALYZE FALSE) ", prepare=False)
                    else:
                        submit(source.con.execute, sql, prefix="EXPLAIN ")
                    result = {}
                if expired.is_set():
                    raise EngineError("Query deadline exceeded")
                return {**result, "ms": (perf_counter() - started) * 1000}
            if export_writer is not None:
                if source.kind == "postgres-live":
                    # A named cursor fetches each batch from one server-side result;
                    # fetchmany on a regular psycopg cursor would buffer it in libpq.
                    with source.con.cursor(name=f"datapug_{uuid4().hex}") as cursor:
                        cursor.execute(sql)
                        count = _export_cursor(cursor, export_writer, cap, expired, pg)
                else:
                    count = _export_cursor(submit(source.con.sql, sql), export_writer, cap, expired)
                return {"total": count}
            backend_result = {}
            catalog_change = (_pg_catalog_change(first, words, tokens) if pg is not None
                              else first in _CATALOG_COMMANDS)
            if source.kind == "postgres-live":
                # Native commands can change the meaning of an OID/attribute
                # pair before the next catalog discovery, even outside Session.
                if catalog_change:
                    source._pg_origin_catalog = None
                # A session with legacy backslash quoting may disagree with
                # the lexer about what is SQL versus string text. No lookup:
                # libpq already tracks the setting at the start of execution.
                native_syntax = (not readonly and not user_transaction and first in _NATIVE_VALUE_WORDS
                                 and source.con.info.parameter_status("standard_conforming_strings") == "on")
                server_cursor = readonly or _pg_previewable(source.con, words, tokens)
                # Never use WITH HOLD (commit would spool the remaining rows),
                # nor a savepoint that would mask an error in the user's transaction.
                transaction = source.con.transaction() if server_cursor and not (readonly or user_transaction) else nullcontext()
                with transaction:
                    columns, dtypes, rows, total, status, fields, preview_warning = _pg_result(
                        source.con, sql, cap, server_cursor=server_cursor, readonly=readonly,
                        offset=offset, submit=submit)
                pageable = server_cursor and not user_transaction
                backend_result["pg_fields"] = fields
                backend_result["origins"] = source.pg_field_origins(fields, len(columns))
                if preview_warning:
                    backend_result["preview_warning"] = preview_warning
                native_result = native_syntax and not transaction_open(source)
                native_read = native_result and (server_cursor or status.startswith("SELECT "))
                native_insert = native_result and status.startswith("INSERT ") and source.con.autocommit
            else:
                columns, dtypes, rows, total, status = _duck_result(source.con, sql, cap, statement_type, offset, submit)
                pageable = statement_type == "SELECT" and not user_transaction
                native_read = statement_type == "SELECT"
                native_insert = statement_type == "INSERT"
                if statement_type == "TRANSACTION" and not readonly:
                    if first in {"BEGIN", "START"}:
                        source._transaction = True
                    elif first in {"COMMIT", "END", "ROLLBACK", "ABORT"}:
                        source._transaction = False
            can_observe_values = bool(columns) and not user_transaction and (
                own_transaction or (native_read and _observable_native_read(words))
                or (native_insert and _observable_insert_returning(tokens))
            )
            # A native command acknowledged during cancellation is still a
            # successful command; never invite a duplicate write.
            if expired.is_set() and (pg is None or readonly):
                raise EngineError("Query deadline exceeded")
            schema_changed = not readonly and catalog_change
            if pg is not None and schema_changed:
                source.pg_visibility = PgVisibility()
                source._pg_transient_catalog = True  # Only a successful rediscovery can be saved.
            return {"columns": columns, "dtypes": dtypes, "rows": rows, "total": total,
                    "ms": (perf_counter() - started) * 1000, "sql": sql,
                    "status": status, "schema_changed": schema_changed, "pageable": pageable,
                    "readonly": own_transaction, "can_observe_values": can_observe_values, **backend_result}
        except (EngineError, ExportError):
            raise
        except Exception as exc:
            if source.kind == "postgres-live" and _postgres_disconnected(source.con, exc):
                disconnected = True
                lost = " Your transaction is no longer available." if user_transaction else ""
                raise EngineError("PostgreSQL connection lost during execution. The outcome may be unknown; "
                                  "nothing was replayed. Check the database before retrying." + lost) from None
            if expired.is_set():
                raise EngineError("Query deadline exceeded") from None
            if failed_command is not None and failed_command[0] is exc:
                _, native, prefix_length, start, parsing = failed_command
                # An original, isolated Parquet catalog has no user-defined
                # views or macros. Dynamic SQL can still bind another query.
                catalog = (source.datasets if source.kind == 'parquet' and source._duck_original_bindings
                           and not any(t.kind in {'word', 'quoted_identifier'} and t.text.strip('"').lower() in
                                       {'query', 'query_table', 'json_execute_serialized_sql'} for t in tokens)
                           else None)
                raise _safe_error(exc, sql=native, position_offset=prefix_length, source_start=start, parsing=parsing,
                                  datasets=catalog) from None
            raise _safe_error(exc) from None
        finally:
            # Join before another query acquires the lane: a stale timer must
            # never cancel the next user statement or the cleanup ROLLBACK.
            timer.cancel()
            timer.join()
            if disconnected or getattr(pg, "wait_expired", False):
                _discard_connection(source)
            elif own_transaction:
                try:
                    if source.kind == "postgres-live":
                        # Give cleanup ROLLBACK its own short reply window rather than
                        # inheriting a query deadline already exhausted by cancellation.
                        if pg is not None:
                            pg.wait_deadline = perf_counter() + _PG_CANCEL_GRACE
                        source.con.rollback()
                    else:
                        source.con.execute("ROLLBACK")
                        source._transaction = False
                except Exception:
                    # Do not return an unsafe connection to subsequent callers.
                    _discard_connection(source)
                    raise EngineError("Read-only transaction cleanup failed; reconnect the source") from None
            if pg is not None:
                pg.wait_deadline = None
            if source.kind == "postgres-live" and source.con is not None and not source.con.closed:
                # Keep the last known user state in case libpq reports UNKNOWN
                # by the next Run (e.g. idle_in_transaction_session_timeout).
                source._transaction = transaction_open(source)
                if source.con.info.transaction_status == psycopg.pq.TransactionStatus.INERROR:
                    source.pg_visibility = PgVisibility()


def _registered_table(source, table):
    if table not in source.datasets:
        raise EngineError("Select an exact registered table name")
    parts = relation_parts(table, dialect=source.dialect)
    if not parts:
        raise EngineError("Invalid registered table identifier")
    return relation_name(*parts)


def sample_rows(source: DataSource, table: str, columns, limit=20) -> dict:
    quoted_table = _registered_table(source, table)
    available = {column.name for column in source.datasets[table]["columns"]}
    selected = tuple(columns) if columns is not None else tuple(column.name for column in source.datasets[table]["columns"])
    if not selected or any(column not in available for column in selected):
        raise EngineError("Select exact registered column names")
    cap = _row_limit(limit)
    sql = f"SELECT {', '.join(quote_identifier(column) for column in selected)} FROM {quoted_table}"
    return execute_sql(source, sql, max_rows=cap, readonly=True)


def column_values(source: DataSource, dataset: str, column: str, limit=100) -> tuple[list[object], bool]:
    quoted_table = _registered_table(source, dataset)
    if column not in {item.name for item in source.datasets[dataset]["columns"]}:
        raise EngineError("Select an exact registered column name")
    cap = _row_limit(limit)
    result = execute_sql(source,
                         f"SELECT DISTINCT {quote_identifier(column)} FROM {quoted_table} ORDER BY 1 LIMIT {cap + 1}",
                         max_rows=cap, readonly=True)
    return [row[0] for row in result["rows"]], result["total"] > len(result["rows"])
