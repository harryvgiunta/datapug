"""Offline binding checks on authored DML. Never parse, normalize, or execute the command."""
from __future__ import annotations

from collections.abc import Iterator

from sqlglot import exp
from sqlglot.expressions.dml import DML

from datapug.sql import SchemaContext, relation_parts


# None means that the relation exists in scope, but its fields are not known.
type _Fields = frozenset[str] | None
type _Scope = dict[str, _Fields]
type _Problem = tuple[int, int, str]
_FOLD = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
_SYSTEM = {
    'postgres': {'tableoid', 'xmin', 'cmin', 'xmax', 'cmax', 'ctid'},
    'duckdb': {'rowid'},
    'sqlite': {'rowid', 'oid', '_rowid_', 'rank'},
}
_SPECIAL_VALUES = {'default', 'user', 'session_user', 'system_user', 'localtime', 'localtimestamp',
                   'merge_action', 'current_catalog', 'current_date', 'current_role', 'current_schema',
                   'current_time', 'current_timestamp', 'current_user'}


class _Bindings:
    def __init__(self, dialect: str, schema: SchemaContext) -> None:
        self.dialect = dialect
        self.schema = schema
        self.ctes: dict[str, _Fields] = {}
        self.routine_names: set[str] | None = None
        self.problems: list[_Problem] = []

    def key(self, identifier: exp.Identifier) -> str:
        name = identifier.name
        if self.dialect != 'postgres' or not identifier.quoted:
            name = name.translate(_FOLD)
        # PostgreSQL's NAMEDATALEN includes the terminator; truncation never splits a character.
        if self.dialect == 'postgres' and len(name.encode('utf-8')) > 63:
            name = name.encode('utf-8')[:63].decode('utf-8', 'ignore')
        return name

    def physical(self, parts: tuple[str, ...]) -> _Fields:
        table = self.schema.visible_table(parts, self.dialect)
        if table is None or not table.columns:
            return None
        fields = {c.name if self.dialect == 'postgres' else c.name.translate(_FOLD) for c in table.columns}
        fields.update(_SYSTEM[self.dialect])
        if self.dialect == 'sqlite':  # FTS exposes a hidden column named for the virtual table.
            fields.add(parts[-1])
        return frozenset(fields)

    def error(self, token: exp.Expr, message: str) -> None:
        start, end = token.meta_get('start'), token.meta_get('end')
        if isinstance(start, int) and isinstance(end, int) and 0 <= start <= end:
            self.problems.append((start, end + 1, message))

    def query_fields(self, query: exp.Expr, alias: exp.TableAlias | None) -> _Fields:
        """Names only when every projection has an authored name and produces one field."""
        if not isinstance(query, exp.Select):
            return None
        columns = alias.columns if alias else ()
        names = []
        for i, item in enumerate(query.expressions):
            if isinstance(item, exp.Alias):
                token = item.args['alias']
                item = item.this
            elif isinstance(item, exp.Column):
                token = item.this
            else:
                token = None
            if not isinstance(item, (exp.Column, exp.Literal)) or item.is_star:
                return None
            if i < len(columns):
                token = columns[i]
            if not isinstance(token, exp.Identifier):
                return None
            names.append(self.key(token))
        # DuckDB auto-renames duplicate result columns in a derived source.
        return frozenset(names) if len(set(names)) == len(names) else None

    def source(self, node: exp.Expr, scope: _Scope, joins: list[exp.Expr], *, target: bool = False) -> bool:
        """Return false when the source may introduce names we could not inventory."""
        alias = node.args.get('alias')
        name = alias.this if isinstance(alias, exp.TableAlias) else None
        fields = None
        if isinstance(node, exp.Table) and isinstance(node.this, exp.Identifier):
            parts = tuple(self.key(p) for p in node.parts if isinstance(p, exp.Identifier))
            name = name or node.this
            if not target and len(parts) == 1 and parts[0] in self.ctes:
                fields = self.ctes[parts[0]]
            else:
                fields = self.physical(parts)
            if alias and alias.columns:
                fields = None  # May rename only a prefix of the physical columns.
        elif isinstance(node, exp.Subquery) and isinstance(name, exp.Identifier):
            fields = self.query_fields(node.this, alias)
        elif not isinstance(node, (exp.Table, exp.Values, exp.Subquery, exp.Lateral, exp.Unnest)):
            return False
        if not isinstance(name, exp.Identifier) or node.args.get('pivots'):
            return False
        key = self.key(name)
        scope[key] = None if key in scope else fields
        for join in node.args.get('joins') or ():
            if not self.source(join.this, scope, joins):
                return False
            if join.args.get('on') is not None:
                joins.append(join.args['on'])
        return True

    def target_field(self, node: exp.Expr, fields: _Fields) -> None:
        if isinstance(node, exp.Tuple):
            for item in node.expressions:
                self.target_field(item, fields)
        elif isinstance(node, exp.Bracket):
            self.target_field(node.this, fields)
        else:
            # A dotted assignment target in PostgreSQL is composite-field assignment,
            # not a read of a qualified column. Its first identifier names the column.
            if isinstance(node, exp.Column):
                if self.dialect != 'postgres' and node.table:
                    return
                node = node.parts[0]
            if isinstance(node, exp.Identifier) and fields is not None and self.key(node) not in fields:
                self.error(node, f'Unknown target column: {node.name}')

    def duplicate_target(self, target: exp.Expr, seen: set[str]) -> None:
        # SQLite accepts repeated INSERT columns and repeated SET assignments.
        # Distinct subscripts or composite fields may share their base column in PG.
        if self.dialect == 'sqlite':
            return
        if isinstance(target, exp.Column) and len(target.parts) == 1:
            target = target.this
        if isinstance(target, exp.Identifier):
            name = self.key(target)
            if name in seen:
                self.error(target, f'Duplicate target column: {target.name}')
            seen.add(name)

    def insert_width(self, targets: list[exp.Expr], values: exp.Expr | None) -> None:
        # No implicit catalog width: PostgreSQL permits trailing columns to default.
        if not isinstance(values, exp.Values) or not targets or not values.expressions:
            return
        row = values.expressions[0]
        if not isinstance(row, exp.Tuple) or not all(isinstance(t, exp.Identifier) for t in targets):
            return
        cells = row.expressions
        if len(cells) == len(targets) or not all(isinstance(c, (exp.Literal, exp.Null, exp.Boolean)) for c in cells):
            return
        # Nonuniform VALUES rows are already diagnosed by the projection checker.
        if any(not isinstance(r, exp.Tuple) or len(r.expressions) != len(cells) for r in values.expressions[1:]):
            return
        token = cells[len(targets)] if len(cells) > len(targets) else targets[len(cells)]
        message = f'INSERT has {len(targets)} target columns but {len(cells)} values per row.'
        if span := token.meta_get('width_span'):
            self.problems.append((*span, message))
        else:
            self.error(token if token.meta_get('start') is not None else targets[-1], message)

    def assignments(self, node: exp.Expr, fields: _Fields, scope: _Scope) -> None:
        seen: set[str] = set()
        for item in node.expressions:
            if isinstance(item, exp.EQ):
                self.duplicate_target(item.this, seen)
                self.target_field(item.this, fields)
                self.value(item.expression, scope)

    def computed_field(self, key: str) -> bool:
        # PostgreSQL accepts row.function for a function taking the composite row.
        if self.dialect != 'postgres':
            return False
        if self.routine_names is None:
            self.routine_names = {parts[-1] for r in self.schema.routines
                                  if (parts := relation_parts(r.name, dialect='postgres'))}
        return key in self.routine_names

    def column(self, node: exp.Column, scope: _Scope, bare: bool) -> None:
        qualifier = node.args.get('table')
        if qualifier is None and bare and isinstance(node.this, exp.Identifier) and scope:
            key = self.key(node.this)
            # Check plain operands only. Some functions have special name grammar;
            # quoted SQLite value expressions can also be string literals.
            if (isinstance(node.parent, (exp.Binary, exp.Where, exp.Returning))
                    and not (self.dialect == 'sqlite' and node.this.quoted)
                    and key not in _SPECIAL_VALUES and key not in scope
                    and all(f is not None and key not in f for f in scope.values())):
                self.error(node.this, f'Unknown column: {node.name}')
            return
        # A three- or four-part reference may include a schema, catalog or struct path.
        if not isinstance(qualifier, exp.Identifier) or node.db or node.catalog:
            return
        key = self.key(qualifier)
        if key not in scope:
            if self.dialect == 'duckdb' and any(f is None or key in f for f in scope.values()):
                return  # A struct column can be dereferenced without a relation alias.
            self.error(qualifier, f'Unknown table or alias: {qualifier.name}')
        elif (fields := scope[key]) is not None and isinstance(node.this, exp.Identifier):
            key = self.key(node.this)
            if key not in fields and not self.computed_field(key):
                self.error(node.this, f'Unknown column on {qualifier.name}: {node.name}')

    def value(self, node: object, scope: _Scope, *, bare: bool = True) -> None:
        if not isinstance(node, exp.Expr):
            return
        # SQLGlot also represents some non-value constructs as Columns (e.g. a
        # qualified collation name). Only descend into the operand of COLLATE.
        boundaries = (exp.Query, exp.With, exp.DataType, exp.Lambda, exp.Collate, exp.Table, DML)
        for part in node.walk(prune=lambda e: isinstance(e, boundaries)):
            if isinstance(part, exp.Column):
                self.column(part, scope, bare)
            elif isinstance(part, exp.Collate):
                self.value(part.this, scope, bare=bare)
            elif isinstance(part, exp.Subquery):
                self.value(part.this, scope)
            elif isinstance(part, exp.Select):
                self.select(part, scope)

    def select(self, query: exp.Select, outer: _Scope) -> None:
        # Narrow scalar/EXISTS correlation only. Lateral sources, local WITH,
        # pivots and set operations have their own namespaces; leave them alone.
        if set(query.args) - {'kind', 'hint', 'distinct', 'expressions', 'limit', 'exclude',
                               'operation_modifiers', 'from_', 'joins', 'where', 'group', 'having',
                               'order', 'offset'}:
            return
        local: _Scope = {}
        joins: list[exp.Expr] = []
        from_ = query.args.get('from_')
        if from_ and not self.source(from_.this, local, joins):
            return
        for join in query.args.get('joins') or ():
            if not self.source(join.this, local, joins):
                return
            if join.args.get('on') is not None:
                joins.append(join.args['on'])
        scope = outer | local
        for piece in (*joins, *query.expressions, query.args.get('where'), query.args.get('having')):
            self.value(piece, scope, bare=False)

    def command(self, stmt: exp.Expr) -> None:
        dest = stmt.this
        if isinstance(dest, exp.Schema):
            dest = dest.this
        if not isinstance(dest, exp.Table) or not isinstance(dest.this, exp.Identifier):
            return
        with_ = stmt.args.get('with_')
        if with_:
            for cte in with_.expressions:
                alias = cte.args.get('alias')
                if not isinstance(alias, exp.TableAlias) or not isinstance(alias.this, exp.Identifier):
                    return
                self.ctes[self.key(alias.this)] = None if with_.recursive else self.query_fields(cte.this, alias)
        target: _Scope = {}
        joins: list[exp.Expr] = []
        if not self.source(dest, target, joins, target=True) or len(target) != 1:
            return
        fields = next(iter(target.values()))
        sources: _Scope = {}
        using = stmt.args.get('using')
        if isinstance(using, exp.Expr):
            using = (using,)
        for source in using or ():
            if not self.source(source, sources, joins):
                return
        from_ = stmt.args.get('from_')
        if from_ and not self.source(from_.this, sources, joins):
            return
        scope = target | sources
        for ambiguous in target.keys() & sources.keys():
            scope[ambiguous] = None
        for cond in joins:
            self.value(cond, sources if self.dialect == 'postgres' else scope)
        self.value(stmt.args.get('where'), scope)
        if isinstance(stmt, exp.Update):
            self.assignments(stmt, fields, scope)
        elif isinstance(stmt, exp.Insert):
            if isinstance(stmt.this, exp.Schema):
                seen: set[str] = set()
                for item in stmt.this.expressions:
                    self.duplicate_target(item, seen)
                    self.target_field(item, fields)
                self.insert_width(stmt.this.expressions, stmt.expression)
            self.value(stmt.expression, {})  # The INSERT target is not a source of its input.
            conflict = stmt.args.get('conflict')
            if isinstance(conflict, exp.OnConflict):
                upsert = target | {'excluded': fields}
                for item in conflict.args.get('conflict_keys') or ():
                    item = item.this if isinstance(item, exp.Ordered) else item
                    if isinstance(item, exp.Column) and not item.table:
                        self.target_field(item, fields)
                    else:
                        self.value(item, target)
                self.value(conflict.args.get('index_predicate'), target)
                self.assignments(conflict, fields, upsert)
                self.value(conflict.args.get('where'), upsert)
        elif isinstance(stmt, exp.Merge):
            self.value(stmt.args.get('on'), scope)
            whens = stmt.args.get('whens')
            for when in whens.expressions if whens else ():
                visible = scope
                if self.dialect == 'postgres' and not when.args.get('matched'):
                    visible = target if when.args.get('source') else sources
                self.value(when.args.get('condition'), visible)
                action = when.args.get('then')
                if isinstance(action, exp.Update):
                    self.assignments(action, fields, visible)
                elif isinstance(action, exp.Insert):
                    self.target_field(action.this, fields)
                    self.value(action.expression, visible)
        returning = stmt.args.get('returning')
        if isinstance(returning, exp.Returning) and not returning.args.get('into'):
            visible = scope.copy()
            if self.dialect == 'postgres':
                for pseudo in ('old', 'new'):
                    visible[pseudo] = None if pseudo in visible else fields
            elif self.dialect == 'sqlite':
                # SQLite RETURNING resolves target qualifiers by the original table name.
                visible = target | {self.key(dest.this): fields}
            elif self.dialect == 'duckdb':
                # USING/FROM sources are visible to the action, not its RETURNING list.
                visible = target
            for item in returning.expressions:
                self.value(item, visible)


def dml_binding_problems(statement: exp.Expr, dialect: str, schema: SchemaContext) -> Iterator[_Problem]:
    """Yield half-open SQLGlot input spans; the caller maps them to the editor draft."""
    if dialect not in _SYSTEM or not isinstance(statement, (exp.Insert, exp.Update, exp.Delete, exp.Merge)):
        return
    if dialect == 'sqlite' and (isinstance(statement, exp.Merge) or statement.args.get('using')):
        return
    bindings = _Bindings(dialect, schema)
    try:
        bindings.command(statement)
    except RecursionError:
        return  # Too deeply nested for the advisory check; never publish partial errors.
    yield from bindings.problems
