"""Compare an executed wildcard result with catalog metadata, never validate or rewrite SQL."""
from collections.abc import Iterator

from sqlglot import Dialect, exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope
from sqlglot.tokenizer_core import TokenType

from datapug.sql import relation_name, relation_parts

_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _projection(scope: Scope, cte_names: set[str], depth: int = 0) -> Iterator[tuple[str, ...] | None]:
    """Yield one table per star, or None for a known single-column expression."""
    query = scope.expression
    if (depth >= 16 or not isinstance(query, exp.Select) or scope.outer_columns
            or query.args.get("laterals") or query.args.get("pivots")):
        raise ValueError
    sources = scope.selected_sources
    for item in query.expressions:
        star = item.this if isinstance(item, exp.Column) else item
        if not isinstance(star, exp.Star):
            value = item.unalias()
            if isinstance(value, (exp.Column, exp.Literal, exp.Null, exp.Boolean)) and not value.is_star:
                yield None
                continue
            raise ValueError  # Do not guess the width of a native expression such as DuckDB COLUMNS().
        if any(star.args.values()):
            raise ValueError
        if isinstance(item, exp.Column):
            if item.db or item.catalog or item.table not in sources:
                raise ValueError
            bindings = (sources[item.table],)
        else:
            joins = query.args.get("joins") or ()
            if any(j.args.get("using") or j.method or j.kind in {"SEMI", "ANTI"} for j in joins):
                raise ValueError  # Merged fields do not follow simple catalog order.
            bindings = sources.values()  # SQLGlot preserves FROM/JOIN order here.
        for node, source in bindings:
            if node.alias_column_names or any(node.args.get(k) for k in ("pivots", "joins", "ordinality", "rows_from")):
                raise ValueError
            if isinstance(source, Scope):
                yield from _projection(source, cte_names, depth + 1)
            elif isinstance(source, exp.Table) and all(isinstance(p, exp.Identifier) for p in source.parts):
                # SQLite allows forward CTE references without RECURSIVE. SQLGlot may
                # expose them as physical tables in an earlier sibling's scope.
                if len(source.parts) == 1 and source.name in cte_names:
                    raise ValueError
                yield tuple(p.name for p in source.parts)
            else:
                raise ValueError


def _outside_catalog(path: tuple[str, ...], dialect: str) -> bool:
    if dialect == "sqlite":
        return path[-1].startswith(("sqlite_", "_cf_")) or len(path) > 1 and path[:-1] != ("main",)
    if dialect == "postgres":
        if len(path) == 1:
            return path[0].startswith("pg_")
        schema = path[-2]
        return schema == "information_schema" or schema.startswith("pg_") and not schema.startswith("pg_temp")
    return False


def _entry(path: tuple[str, ...], dialect: str, catalog: dict, origin: tuple[str, str] | None) -> dict | None:
    if found := catalog.get(relation_name(*path)):
        return found
    if dialect == "postgres" and origin and (len(path) == 1 or path[:-1] == ("pg_temp",)):
        # Honor temp/search-path shadowing, but an old OID mapping can predate a table rename.
        found = catalog.get(origin[0])
        parts = relation_parts(origin[0]) if found else None
        return found if parts and parts[-1] == path[-1] else None
    if dialect == "duckdb" and path in {("data",), ("main", "data")} and "data" in catalog:
        return catalog["data"]
    match = None
    for key, entry in catalog.items():
        parts = relation_parts(key, dialect=dialect)
        if not parts:
            continue
        if dialect != "postgres":
            parts = tuple(part.translate(_ASCII_LOWER) for part in parts)
            if len(parts) == 1:
                parts = ("main", *parts)
        if parts == path or len(path) == 1 and parts[-1:] == path:
            if match is not None:
                raise ValueError  # Ambiguous unqualified source and no wire origin.
            match = entry
    return match


def _mismatch(projection: list[tuple[str, ...] | None], dialect: str, catalog: dict, result: dict) -> bool:
    names = result["columns"]
    fields = result.get("pg_fields", ())
    origins = result.get("origins", ())
    offset = 0
    seen = set()
    for path in projection:
        if path is None:
            if dialect == "sqlite" and offset < len(names):
                seen.add(names[offset].translate(_ASCII_LOWER))
            offset += 1
            continue
        entry = _entry(path, dialect, catalog, origins[offset] if offset < len(origins) else None)
        if entry is None:
            return True  # The successful query reached a table absent from discovery.
        expected = entry.get("pg_fields", ())
        for ordinal, column in enumerate(entry["columns"]):
            if offset >= len(names):
                return True
            if dialect == "sqlite":
                # SQLite's bounded outer read disambiguates duplicate result names.
                key = column.name.translate(_ASCII_LOWER)
                if key not in seen and names[offset] != column.name:
                    return True
                seen.add(key)
            elif names[offset] != column.name:
                return True
            if dialect == "duckdb" and result["dtypes"][offset] != column.type:
                return True
            if fields and expected:
                oid, attr, typ, modifier = expected[ordinal]
                actual_oid, actual_attr, actual_type, actual_mod = fields[offset]
                if actual_oid and ((oid, attr) != (actual_oid, actual_attr)
                                   or typ is not None and (typ, modifier) != (actual_type, actual_mod)):
                    return True
            offset += 1
    return offset != len(names)


def wildcard_schema_drift(sql: str, dialect: str, catalog: dict, result: dict) -> bool:
    """A mismatch requests native discovery; result labels are never used to construct a catalog."""
    if "*" not in sql or len(sql) > 100_000:
        return False
    try:
        parser = Dialect.get_or_raise(dialect)
        tokens = parser.tokenize(sql)
        if (not tokens or len(tokens) > 12_000 or tokens[0].token_type not in
                {TokenType.SELECT, TokenType.WITH, TokenType.FROM, TokenType.L_PAREN}):
            return False  # Never feed a utility command to the parser's textual fallback/logger.
        statements = parser.parser().parse(tokens, sql)
        query = statements[0] if len(statements) == 1 else None
        if not isinstance(query, exp.Select) or not any(item.is_star for item in query.expressions):
            return False
        for node in query.find_all(exp.Identifier):
            if dialect != "postgres" or not node.quoted:
                node.set("this", node.name.translate(_ASCII_LOWER))
        scope = build_scope(query)
        if scope is None:
            return False
        projection = []
        cte_names = {cte.alias for cte in query.find_all(exp.CTE)}
        for path in _projection(scope, cte_names):
            if len(projection) == 256 or path and _outside_catalog(path, dialect):
                return False
            projection.append(path)
        return any(projection) and _mismatch(projection, dialect, catalog, result)
    except (SqlglotError, KeyError, ValueError, RecursionError):
        return False
