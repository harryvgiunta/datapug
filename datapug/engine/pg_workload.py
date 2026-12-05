"""Explicit local workload review. No discovery hooks, SQL history or provider tools."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from time import perf_counter

import psycopg
from psycopg import sql

from datapug.sql import SqlError, lex_sql, quote_identifier, relation_parts
from .datasources import (
    DataSource, EngineError, _PG_RELATION_ACCESS, _PG_TABLE_GRANT, _discard_connection, _safe_error, transaction_open,
)
from .execute import explain_sql

SHAPE_LIMIT = 20
INDEX_LIMIT = 32
COLUMN_LIMIT = 128
_DEFINITION_LIMIT = 8192


@dataclass(frozen=True, slots=True)
class Shape:
    query_id: int
    calls: int
    total_ms: float
    rows: int
    since: datetime | None


@dataclass(frozen=True, slots=True)
class Index:
    name: str
    unique: bool
    primary: bool
    constraint: str | None
    valid: bool
    scans: int | None
    definition: str | None
    first_key: str | None


@dataclass(frozen=True, slots=True)
class Table:
    name: str
    columns: tuple[tuple[str, str], ...]
    columns_cut: bool
    indexes: tuple[Index, ...]
    indexes_cut: bool
    inserts: int | None
    updates: int | None
    deletes: int | None
    sequential_scans: int | None


@dataclass(frozen=True, slots=True)
class Estimate:
    query_id: int | None
    nodes: tuple[str, ...]
    filter_column: str | None
    truncated: bool


@dataclass(frozen=True, slots=True)
class Evidence:
    observed: datetime
    database_reset: datetime | None
    tracking_counts: bool
    extension_status: str
    extension_reset: datetime | None
    shapes: tuple[Shape, ...]
    shapes_cut: bool
    table: Table | None
    estimate: Estimate | None
    table_withheld: bool = False

    def review(self) -> str:
        if self.estimate is None:
            return 'No approved plan; query-to-table association unknown.'
        shape = next((s for s in self.shapes if s.query_id == self.estimate.query_id), None)
        if shape is None:
            return 'No matching server query ID in the displayed workload. Index benefit unknown.'
        association = f'Server query ID {shape.query_id} matches this estimate; historical plans are unknown.'
        table = self.table
        column = self.estimate.filter_column
        if (not table or not column or self.estimate.truncated or shape.calls < 2
                or not shape.since or not self.extension_reset or not self.database_reset or not self.tracking_counts
                or table.columns_cut or table.indexes_cut or any(i.definition is None for i in table.indexes)
                or None in (table.inserts, table.updates, table.deletes)):
            return association + ' Insufficient evidence for an index suggestion.'
        key = quote_identifier(column)
        if any(i.first_key == column for i in table.indexes):
            return association + f' An existing index leads with {key}; review its definition before considering changes.'
        return (association + f' Candidate for comparison: an index leading with {key} on {table.name}. '
                'The approved estimate filters a sequential scan by equality on that column. '
                'Compare against existing definitions and write costs on representative data; speedup is unmeasured.')


# Look up extension members, not objects of the same name on the search path.
_EXTENSION = """
SELECT n.nspname, pg_catalog.has_schema_privilege(n.oid, 'USAGE'),
       p.proargnames, pg_catalog.has_function_privilege(p.oid, 'EXECUTE'),
       pg_catalog.has_table_privilege(v.oid, 'SELECT'), pg_catalog.has_table_privilege(info.oid, 'SELECT')
FROM pg_catalog.pg_extension e
JOIN pg_catalog.pg_namespace n ON n.oid=e.extnamespace
LEFT JOIN pg_catalog.pg_proc p ON p.pronamespace=n.oid AND p.proname='pg_stat_statements'
 AND p.pronargs=1 AND p.proargtypes[0]='pg_catalog.bool'::pg_catalog.regtype
 AND EXISTS (SELECT FROM pg_catalog.pg_depend d WHERE d.classid='pg_catalog.pg_proc'::pg_catalog.regclass
             AND d.objid=p.oid AND d.refclassid='pg_catalog.pg_extension'::pg_catalog.regclass
             AND d.refobjid=e.oid AND d.deptype='e')
LEFT JOIN pg_catalog.pg_class v ON v.relnamespace=n.oid AND v.relname='pg_stat_statements'
 AND EXISTS (SELECT FROM pg_catalog.pg_depend d WHERE d.classid='pg_catalog.pg_class'::pg_catalog.regclass
             AND d.objid=v.oid AND d.refclassid='pg_catalog.pg_extension'::pg_catalog.regclass
             AND d.refobjid=e.oid AND d.deptype='e')
LEFT JOIN pg_catalog.pg_class info ON info.relnamespace=n.oid AND info.relname='pg_stat_statements_info'
 AND EXISTS (SELECT FROM pg_catalog.pg_depend d WHERE d.classid='pg_catalog.pg_class'::pg_catalog.regclass
             AND d.objid=info.oid AND d.refclassid='pg_catalog.pg_extension'::pg_catalog.regclass
             AND d.refobjid=e.oid AND d.deptype='e')
WHERE e.extname='pg_stat_statements'
"""


def _statements(con, cur, db_oid):
    cur.execute(_EXTENSION)
    ext = cur.fetchone()
    if not ext:
        return 'pg_stat_statements is not installed in this database.', None, (), False
    namespace, usage, columns, executable, visible, info_access = ext
    if not usage or not visible or not executable:
        return 'No permission to read pg_stat_statements.', None, (), False
    if not {'toplevel', 'total_exec_time'}.issubset(columns or ()):
        return 'Installed pg_stat_statements does not expose the required counters.', None, (), False
    reset = None
    try:
        with con.transaction():  # isolate optional extension failures from the catalog review
            if info_access:
                cur.execute(sql.SQL('SELECT stats_reset FROM {} LIMIT 1').format(
                    sql.Identifier(namespace, 'pg_stat_statements_info')))
                row = cur.fetchone()
                reset = row[0] if row else None
            # false tells the extension not to retrieve representative SQL at all.
            cur.execute(sql.SQL('''SELECT queryid, calls, total_exec_time, rows, {} FROM {}(false)
                WHERE dbid=%s AND userid=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname=current_user)
                  AND toplevel AND queryid <> 0
                ORDER BY total_exec_time DESC, queryid LIMIT %s''').format(
                    sql.SQL('stats_since' if 'stats_since' in columns else 'NULL'),
                    sql.Identifier(namespace, 'pg_stat_statements')), (db_oid, SHAPE_LIMIT + 1))
            rows = cur.fetchall()
    except psycopg.errors.InsufficientPrivilege:
        return 'No permission to read workload counters.', None, (), False
    except psycopg.errors.ObjectNotInPrerequisiteState:
        return 'pg_stat_statements is installed but not active on this server.', None, (), False
    return ('Current role and database, top-level shapes by cumulative execution time.', reset,
            tuple(Shape(*row) for row in rows[:SHAPE_LIMIT]), len(rows) > SHAPE_LIMIT)


def _table(cur, name):
    parts = relation_parts(name)
    if not parts or len(parts) != 2:
        raise EngineError('Select a schema-qualified user table')
    cur.execute(f'''SELECT c.oid, {_PG_TABLE_GRANT}, s.n_tup_ins, s.n_tup_upd, s.n_tup_del, s.seq_scan
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_catalog.pg_stat_all_tables s ON s.relid=c.oid
        WHERE n.nspname=%s AND c.relname=%s AND c.relkind IN ('r','p','m') AND {_PG_RELATION_ACCESS}''', parts)
    row = cur.fetchone()
    if not row:
        raise EngineError('Selected table is no longer visible')
    oid, table_grant, ins, upd, delete, scans = row
    if not table_grant:
        return None  # Index expressions, predicates and INCLUDE items may refer to non-granted columns.
    cur.execute('''SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod)
        FROM pg_catalog.pg_attribute a WHERE a.attrelid=%s AND a.attnum>0 AND NOT a.attisdropped
        ORDER BY a.attnum LIMIT %s''', (oid, COLUMN_LIMIT + 1))
    columns = cur.fetchall()
    cur.execute('''SELECT ix.relname, i.indisunique, i.indisprimary, k.conname,
        i.indisvalid AND i.indisready AND i.indislive, s.idx_scan,
        CASE WHEN length(def.ddl) <= %s THEN def.ddl END, a.attname
        FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class ix ON ix.oid=i.indexrelid
        LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=i.indkey[0] AND a.attnum>0
        LEFT JOIN pg_catalog.pg_constraint k ON k.conindid=i.indexrelid AND k.conrelid=i.indrelid
          AND k.contype IN ('p','u','x')
        LEFT JOIN pg_catalog.pg_stat_all_indexes s ON s.indexrelid=i.indexrelid
        CROSS JOIN LATERAL (SELECT pg_catalog.pg_get_indexdef(i.indexrelid) AS ddl) def
        WHERE i.indrelid=%s ORDER BY ix.relname LIMIT %s''', (_DEFINITION_LIMIT, oid, INDEX_LIMIT + 1))
    indexes = cur.fetchall()
    return Table(name, tuple(columns[:COLUMN_LIMIT]), len(columns) > COLUMN_LIMIT,
                 tuple(Index(*r) for r in indexes[:INDEX_LIMIT]), len(indexes) > INDEX_LIMIT, ins, upd, delete, scans)


def _filter_column(predicate: str, alias: str, table: Table) -> str | None:
    # Only a direct column = literal (optionally cast) is a candidate. Do not infer through expressions.
    if not predicate.startswith('(') or not predicate.endswith(')') or len(predicate) > 4096:
        return None
    expr = predicate[1:-1]
    try:
        tokens = [t for t in lex_sql(expr) if t.kind != 'whitespace']
    except SqlError:
        return None
    eq = next((i for i, t in enumerate(tokens) if t.text == '='), None)
    if eq is None or eq + 1 == len(tokens):
        return None
    parts = relation_parts(expr[:tokens[eq].start])
    rhs = tokens[eq+1:]
    if (not parts or not (len(parts) == 1 or len(parts) == 2 and parts[0] == alias)
            or rhs[0].kind not in {'string', 'number'}):
        return None
    tail = expr[rhs[0].end:].strip()
    if tail and (not tail.startswith('::') or not relation_parts(tail[2:])):
        return None
    return next((name for name, _ in table.columns if name == parts[-1]), None)


def _estimate(result: dict, table: Table | None) -> Estimate:
    # Whitelist display fields. In particular, filters and output expressions can contain literals.
    if not result['plan']:
        return Estimate(None, (), None, True)
    root = result['plan'][0]
    query_id = root.get('Query Identifier')
    target = relation_parts(table.name) if table else None
    nodes = []
    stack = [root['Plan']]
    filters = set()
    while stack and len(nodes) < 64:
        node = stack.pop()
        kind = node['Node Type']
        schema, rel = node.get('Schema'), node.get('Relation Name')
        label = kind
        if table and target == (schema, rel):
            label += f' on {table.name}'
            if kind == 'Seq Scan':
                filters.add(_filter_column(node.get('Filter', ''), node.get('Alias', rel), table))
            index = node.get('Index Name')
            if index and any(i.name == index for i in table.indexes):
                label += f' using {index}'
        nodes.append(f"{label} | estimated rows {node.get('Plan Rows', '?')}, cost {node.get('Total Cost', '?')}")
        stack.extend(reversed(node.get('Plans', ())))
    return Estimate(query_id if type(query_id) is int else None, tuple(nodes),
                    filters.pop() if len(filters) == 1 else None, bool(stack))


def collect_workload(source: DataSource, table: str | None = None, *, approved_sql: str | None = None,
                     timeout: float = 5.0) -> Evidence:
    """One user-requested snapshot, optionally with one explicitly approved estimate on the same session."""
    if source.kind != 'postgres-live':
        raise EngineError('Workload evidence requires connected PostgreSQL')
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise EngineError('A positive workload timeout is required')
    deadline = perf_counter() + min(timeout, 5.0)
    if not source._lock.acquire(blocking=False):
        raise EngineError('Connection is busy; no evidence was read')
    try:
        con = source.con
        if con is None or con.closed:
            raise EngineError('Workload evidence requires connected PostgreSQL')
        if transaction_open(source):
            raise EngineError('Workload review cannot run inside your open transaction')
        if table is not None and table not in source.datasets:
            raise EngineError('Select a table from the current catalog')
        con.wait_deadline = deadline + 1
        try:
            with con.transaction(), con.cursor() as cur:
                cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                cur.execute('SET LOCAL search_path TO pg_catalog, pg_temp')
                cur.execute("SELECT pg_catalog.set_config('statement_timeout', LEAST(%s::bigint, "
                            "NULLIF((EXTRACT(EPOCH FROM pg_catalog.current_setting('statement_timeout')"
                            "::pg_catalog.interval)*1000)::bigint,0))::text,true)",
                            (max(1, math.ceil(min(timeout, 5.0) * 1000)),))
                cur.execute("SELECT datid, stats_reset, pg_catalog.statement_timestamp(), "
                            "pg_catalog.current_setting('track_counts')='on' FROM pg_catalog.pg_stat_database "
                            "WHERE datname=pg_catalog.current_database()")
                db_oid, db_reset, observed, tracking = cur.fetchone()
                selected = _table(cur, table) if table is not None else None
                status, reset, shapes, cut = _statements(con, cur, db_oid)
        finally:
            con.wait_deadline = None
            if con.wait_expired or con.broken:
                _discard_connection(source)
        estimate = None
        if approved_sql is not None:
            remaining = deadline - perf_counter()
            if remaining <= 0:
                raise EngineError('Workload review deadline exceeded before planning')
            estimate = _estimate(explain_sql(source, approved_sql, timeout=remaining, verbose=True), selected)
        return Evidence(observed, db_reset, tracking, status, reset, shapes, cut, selected, estimate,
                        table_withheld=table is not None and selected is None)
    except EngineError:
        raise
    except psycopg.Error as exc:
        raise _safe_error(exc, 'Workload review') from None
    finally:
        source._lock.release()
