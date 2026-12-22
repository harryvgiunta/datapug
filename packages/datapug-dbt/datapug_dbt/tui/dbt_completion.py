"""Completion-only SQL projections for the dbt model and manual test editors."""
from __future__ import annotations

import re
from collections.abc import Callable, Collection
from dataclasses import dataclass, fields, replace
from functools import lru_cache
from itertools import count, product
from pathlib import Path

from datapug.completion.catalog import dialect_name, keywords_for
from datapug.completion.context import _MAX_CHARS, _MAX_TOKENS, _Model, _scan, command_span
from datapug.completion.engine import _following, complete
from datapug.completion.index import _Identity
from datapug.completion.models import Completion, CompletionStyle, Context
from datapug_dbt.dbt import DbtError, _call, _JINJA_OPEN, _yaml
from datapug_dbt.dbt_analysis import _Analysis
from datapug_dbt.dbt_files import DbtFiles, DbtModel
from datapug_dbt.dbt_index import DbtIndex, DbtResource, _Tag, _calls, _tags
from datapug.sql import ColumnDef, SchemaContext, TableDef, relation_parts
from .dbt_join_completion import JOIN_HINT, join_slot, relation_menu


def _pad(tag: str, insertion: str) -> str | None:
    """Keep every offset, including the line endings *inside* multiline tags."""
    blank = re.sub(r"[^\r\n]+", lambda m: " " * len(m[0]), tag)
    if not insertion:
        return blank
    run = re.search(r" {%d}" % len(insertion), blank)
    if run is None:
        return None
    return blank[:run.start()] + insertion + blank[run.end():]


def _shadow(document: str, dialect: str, *,
            bind: Callable[[_Tag], str] | None = None,
            selected_ref: Callable[[list, dict], bool] | None = None,
            names: tuple[str, str] = ("_dbr0_", "_dbr1_")) -> tuple[str, tuple[tuple[int, int], ...]] | None:
    """Map literal refs to temporary relation identifiers, preserving all offsets.

    The result is only for the completion parser. In particular it is not a dbt
    compilation, is never executed, and never replaces the editor's document.
    """
    if len(document) > _MAX_CHARS:
        return None
    if not _JINJA_OPEN.search(document):
        return document, ()
    chunks, spans = [], []
    previous = 0
    # The manual test editor recognizes tags only in native SQL, whereas the
    # dbt model editor owns template spans even in lexically incomplete SQL
    # (notably an unfinished quoted identifier before a templated FROM).
    active = None if bind else {t.start for t in _scan(document, dialect)
                                if t.kind == "symbol" and _JINJA_OPEN.match(document, t.start)}
    last_tag = 0
    for tag in _tags(document):
        last_tag = tag.end
        if active is not None and tag.start not in active:
            continue
        if not tag.closed or tag.broken or tag.kind not in {"#", "{"}:
            return None  # Never flatten alternative branches into a single scope.
        if tag.kind == "#":
            insertion = ""
        elif bind:
            insertion = bind(tag)
        else:
            try:
                kind, args, kwargs = _call(document[tag.body_start:tag.body_end])
            except DbtError:
                return None
            if kind == "config":
                insertion = ""
            elif kind in {"ref", "source"}:
                insertion = names[0] if kind == "ref" and selected_ref and selected_ref(args, kwargs) else names[1]
            else:
                return None
        start, end = tag.start, tag.end
        padded = _pad(document[start:end], insertion)
        if padded is None:
            return None
        chunks.extend((document[previous:start], padded))
        spans.append((start, end))
        previous = end
    if _JINJA_OPEN.search(document, last_tag):
        return None  # The bounded tag scanner stopped before EOF.
    chunks.append(document[previous:])
    return "".join(chunks), tuple(spans)


_CLAUSE_START = re.compile(r"(?:WHERE|JOIN|INNER|LEFT|RIGHT|FULL|CROSS|NATURAL|GROUP|ORDER|HAVING|LIMIT|OFFSET|"
                           r"FETCH|UNION|INTERSECT|EXCEPT|WINDOW|QUALIFY)\b|[,;)]", re.I)


def _template_allows_tail(suffix: str, *, predicate: bool) -> bool:
    """Can an alias/predicate precede the first SQL emitted by *every* following branch?"""
    if not _JINJA_OPEN.match(suffix):
        return True  # The native parser sees a plain SQL suffix.
    # Pending paths have not emitted a clause yet. Never evaluate conditions or macros.
    pending = True
    branches: list[tuple[bool, bool, bool]] = []  # entry, prior arm still pending, has else
    position = 0
    for tag in _tags(suffix):
        text = _following(suffix[position:tag.start], 0)
        if pending and text:
            if not (_CLAUSE_START.match(text) or not predicate and re.match(r"(?:ON|USING)\b", text, re.I)):
                return False
            pending = False
        if not pending and not branches:
            return True
        if not tag.closed or tag.broken:
            return False
        word = tag.tokens[0].text if tag.kind == "%" and tag.tokens else ""
        if word == "if":
            branches.append((pending, False, False))
        elif word in {"elif", "else"}:
            # If the caret is inside the preceding arm, its siblings cannot render with it.
            entry, prior, _ = branches.pop() if branches else (False, False, False)
            branches.append((entry, prior or pending, word == "else"))
            pending = entry
        elif word == "endif":
            if branches:
                entry, prior, has_else = branches.pop()
                pending = pending or prior or (entry and not has_else)
        elif pending and tag.kind != "#":
            return False
        position = tag.end
    tail = _following(suffix, position)
    return not branches and (not pending or not tail or bool(_CLAUSE_START.match(tail))
                             or not predicate and bool(re.match(r"(?:ON|USING)\b", tail, re.I)))


def _capture_start(tag: _Tag) -> str:
    if tag.kind != '%' or not tag.tokens:
        return ''
    word = tag.tokens[0].text
    if word in {'macro', 'docs', 'test', 'snapshot', 'materialization'} or (
            word == 'set' and not any(t.text == '=' for t in tag.tokens)):
        return word
    return ''


def _join_paths(document: str, offset: int):
    """Keep authored offsets on each reachable if arm; never concatenate alternatives."""
    always, groups, stack = [], [], []
    captures = []
    last = 0
    for tag in _tags(document):
        last = tag.end
        if not tag.closed or tag.broken or tag.start < offset < tag.end:
            return
        if tag.kind == 'raw':
            if _JINJA_OPEN.search(document, tag.body_start, tag.body_end):
                return  # Literal raw text must not be reinterpreted as a template later.
            always.extend(((tag.start, tag.body_start), (tag.body_end, tag.end)))
            continue
        if tag.kind != '%':
            continue
        word = tag.tokens[0].text if tag.tokens else ''
        if capture := _capture_start(tag):
            captures.append((capture, tag.start))
        elif captures:
            if word == 'end' + captures[-1][0]:
                _, start = captures.pop()
                if start <= offset < tag.end:
                    return
                always.append((start, tag.end))
        elif word == 'if':
            stack.append(([], tag.end, False))
        elif word in {'elif', 'else', 'endif'}:
            if not stack:
                return
            arms, start, has_else = stack.pop()
            arms.append((start, tag.start))
            if word == 'endif':
                if not has_else:
                    arms.append((tag.start, tag.start))  # implicit empty else
                groups.append(arms)
            elif not has_else:
                stack.append((arms, tag.end, word == 'else'))
            else:
                return
        elif word not in {'set', 'do'}:
            return  # Unknown output or loop iteration count.
        always.append((tag.start, tag.end))
    if stack or captures or _JINJA_OPEN.search(document, last):
        return
    choices, paths = [], 1
    for arms in groups:
        active = next((arm for arm in arms if arm[0] <= offset <= arm[1] and arm[0] != arm[1]), None)
        options = (active,) if active is not None else arms
        paths *= len(options)
        if paths > 8:
            return  # Never guess or expand an unbounded product on a keystroke.
        choices.append(options)
    for selected in product(*choices):
        hidden = always + [arm for arms, kept in zip(groups, selected) for arm in arms if arm != kept]
        if not hidden:
            yield document
            continue
        chunks, position = [], 0
        for start, end in sorted(hidden):
            if end <= position:
                continue
            chunks.extend((document[position:start], _pad(document[max(position, start):end], '')))
            position = end
        yield ''.join(chunks) + document[position:]


def _empty_config(document: str, tag: _Tag) -> bool:
    if tag.tokens and tag.tokens[0].text == 'config':
        try:
            return _call(document[tag.body_start:tag.body_end])[0] == 'config'
        except DbtError:
            pass  # A compound expression starting with config need not emit empty SQL.
    return False


def _join_relations(index: DbtIndex | None, document: str, offset: int, schema: SchemaContext, dialect: str,
                    *, style: CompletionStyle | None = None):
    slots, reserved = [], set()
    occupied = set(re.findall(r'_j([0-9a-f]+)_', document.casefold()))
    marker = next(f'_j{i:x}_' for i in count() if f'{i:x}' not in occupied)

    def bind(tag: _Tag) -> str:
        if _empty_config(document, tag):
            return ''
        call = next((c for c in _calls((tag,)) if c.standalone and not c.dynamic), None)
        if call and index is not None and (resource := index.resolve(call.kind, call.args, call.kwargs)) is not None:
            physical = relation_parts(resource.relation or resource.artifact_relation, dialect=dialect) if (resource.relation or resource.artifact_relation) else ()
            reserved.add(physical[-1] if physical else resource.name)
        return marker

    for path in _join_paths(document, offset):
        projected = _shadow(path, dialect, bind=bind)
        if projected is None or (slot := join_slot(projected[0], document, offset, dialect, schema)) is None:
            return None
        if any(marker in r.name for r in slot.context.ctes):
            return None  # A template-generated CTE name cannot be an authored candidate.
        slots.append(slot)
    return relation_menu(index, document, schema, dialect, slots, reserved, style=style) if slots else None


@lru_cache(maxsize=32)
def _projection(document: str, dialect: str) -> tuple[str, ...]:
    shadow = _shadow(document, dialect)
    if shadow is None:
        return ()
    text, spans = shadow
    tokens = tuple(token for token in _scan(text, dialect) if token.kind not in {"comment", "whitespace"})
    if not tokens or len(tokens) > _MAX_TOKENS or tokens[0].text.upper() not in {"SELECT", "WITH"}:
        return ()
    parser = _Model(text, tokens, SchemaContext(), dialect)
    end = next((index for index in parser.top(0, len(tokens)) if tokens[index].text == ";"), len(tokens))
    span = parser.query(0, end).projection_span
    if span is None:
        return ()
    names = []
    keywords = keywords_for(dialect)
    for lo, hi in parser.split(*span):
        if lo >= hi:
            continue
        alias = (hi - 2 if hi - lo >= 3 and parser.upper(hi - 2) == "AS"
                 and hi - 2 in parser.top(lo, hi) else None)
        start = alias + 1 if alias is not None else lo
        if any(a <= tokens[start].start < b for a, b in spans):
            continue
        written = tokens[start:hi]
        if any(token.kind != "quoted_identifier" and (
                token.kind != "word" or token.text.upper() in keywords) for token in written[::2]):
            continue
        parts = relation_parts(text[written[0].start:written[-1].end], dialect=dialect)
        if parts is not None:
            names.append(parts[-1])
    return tuple(names)


def model_columns(project: DbtFiles, model: DbtModel, dialect: str,
                  drafts: dict[str, str]) -> tuple[ColumnDef, ...]:
    """Use selected-model properties and explicitly named SQL outputs, never guesses."""
    def read(path: str) -> str:
        return drafts[path] if path in drafts else project.read(path, missing=True).text

    entries = DbtFiles._entries
    try:
        data = _yaml(read(model.properties), Path(model.properties))
    except (DbtError, OSError):
        data = {}
    columns: dict[str, ColumnDef] = {}
    for entry in entries(data, "models"):
        if entry.get("name") != model.name:
            continue
        base = entries(entry, "columns")
        items = base
        if model.version:
            version = next((item for item in entries(entry, "versions") if str(item.get("v")) == model.version), None)
            if version is None:
                continue
            items = entries(version, "columns")
            if "columns" not in version:
                items = base
            else:
                inherited = []
                for item in items:
                    include, exclude = item.get("include"), item.get("exclude")
                    for column in base:
                        name = column.get("name")
                        if (include == "all" or isinstance(include, list) and name in include) and not (
                                isinstance(exclude, list) and name in exclude):
                            inherited.append(column)
                items = inherited + items  # A version's explicit entry wins.
        elif entries(entry, "versions"):
            continue
        for item in items:
            name, dtype, doc = item.get("name"), item.get("data_type"), item.get("description")
            if isinstance(name, str) and name and name.isprintable():
                columns[name] = ColumnDef(name, dtype[:256] if isinstance(dtype, str) else "",
                                          doc[:2048] if isinstance(doc, str) else "")
        break
    if Path(model.path).suffix.lower() == ".sql":
        try:
            for name in _projection(read(model.path), dialect):
                columns.setdefault(name, ColumnDef(name, ""))
        except (DbtError, OSError):
            pass  # Unreadable/unsupported SQL must not hide available YAML columns.
    return tuple(columns.values())


def _unqualify_shadow_column(insert: str, markers: Collection[str]) -> tuple[str, str]:
    """Remove an unambiguous shadow qualifier from a column insertion."""
    start = len(insert) - len(insert.lstrip())
    marker, dot, component = insert[start:].partition('.')
    return (insert[:start] + component, marker) if dot and marker in markers else (insert, '')


class DbtTestCompletion:
    def __init__(self, model: DbtModel, package: str, dialect: str, columns: tuple[ColumnDef, ...],
                 *, qualify_columns: bool = True, auto_cte_from: bool = False) -> None:
        self.model, self.package, self.dialect, self.columns = model, package, dialect, columns
        self.qualify_columns = qualify_columns
        self.auto_cte_from = auto_cte_from
        self._column_names = "\n".join(column.name.casefold() for column in columns)
        self._schema_marker = ""
        self._schema = SchemaContext()

    def _selected_ref(self, args: list, kwargs: dict) -> bool:
        return (args in ([self.model.name], [self.package, self.model.name])
                and not (kwargs.keys() - {"v", "version"}) and len(kwargs) <= 1
                and str(kwargs.get("v", kwargs.get("version", ""))) == self.model.version)

    def __call__(self, document: str, offset: int, manual: bool) -> Completion:
        blocked = Completion(Context(offset, offset, blocked=True))
        if len(document) > _MAX_CHARS or command_span(document, offset, dialect=self.dialect) is not None:
            return blocked
        folded = document.casefold()
        names = (f"_dbr{index:x}_" for index in count())
        markers = (next(name for name in names if name not in folded and name not in self._column_names),
                   next(name for name in names if name not in folded and name not in self._column_names))
        projected = _shadow(document, self.dialect, selected_ref=self._selected_ref, names=markers)
        if projected is None:
            return blocked
        text, spans = projected
        if any(a <= offset < b for a, b in spans):
            return blocked
        marker, unknown = markers
        if marker != self._schema_marker:
            self._schema_marker = marker
            self._schema = SchemaContext((TableDef(marker, columns=self.columns),))
        schema = self._schema if marker in text else SchemaContext()
        result = complete(text, offset, schema, dialect=self.dialect, manual=manual,
                          auto_from=False, auto_cte_from=self.auto_cte_from, qualify_columns=self.qualify_columns)
        scoped = any(relation.table == marker and relation.reference == marker for relation in result.context.relations)
        proposals = []
        for item in result.items:
            if item.kind == "column" and item.table in markers:
                continue  # An unbound shadow pool column has no authored source.
            start = result.context.start if item.start is None else item.start
            end = result.context.end if item.end is None else item.end
            if any(start < b and end > a for a, b in spans):
                continue
            insert = item.insert
            if scoped and item.kind == "column" and not item.label.startswith(marker + "."):
                # An unaliased ref has no known SQL qualifier. Unambiguous
                # native column labels can be inserted without it.
                insert, _ = _unqualify_shadow_column(insert, (marker,))
            if any(name in value.casefold() for name in markers for value in (item.label, insert)):
                continue
            detail = item.detail.replace(marker, self.model.name).replace(unknown, "dbt relation")
            proposals.append(replace(item, insert=insert, detail=detail, table=None))
        return replace(result, items=tuple(proposals))


@dataclass(frozen=True, kw_only=True)
class _BoundSchema(SchemaContext):
    """Lookup-only dbt relations on top of an existing immutable native catalog."""

    native: SchemaContext
    bindings: dict[str, TableDef] | None = None

    def __post_init__(self) -> None:
        # Share the catalog, indexes and routines; never rebuild the column pool
        # per keystroke. Nor should an unbound SELECT offer arbitrary pool fields.
        for field in fields(SchemaContext):
            value = () if field.name == "pool" else getattr(self.native, field.name)
            object.__setattr__(self, field.name, value)

    def table_by_name(self, name: str, *, dialect: str | None = None) -> TableDef | None:
        if dialect is None:
            dialect = self.dialect
        if self.bindings is None:
            return _physical_table(self.native, name, dialect)
        return self.bindings.get(name) or self.native.table_by_name(name, dialect=dialect)


# Cache one immutable snapshot by identity: hashing SchemaContext walks its
# columns. A target switch replaces the lookup instead of accumulating catalogs.
_physical_cache: tuple[SchemaContext, str, dict[tuple[str, ...], TableDef | None]] | None = None


def _physical_table(schema: SchemaContext, relation: str, dialect: str) -> TableDef | None:
    if not relation:
        return None
    if dialect == 'postgres':
        return schema.visible_table(relation_parts(relation, dialect=dialect) or (), dialect)
    default = schema.default_schema or ("main" if dialect == "sqlite" else None)

    def identity(name: str) -> tuple[str, ...]:
        parts = relation_parts(name, dialect=dialect) or ()
        if dialect == "duckdb" and len(parts) == 3 and parts[0].lower() == "memory":
            parts = parts[1:]
        # DuckDB Parquet and D1 cache default-namespace tables unqualified.
        if len(parts) == 1 and default:
            parts = (default, *parts)
        return tuple(part.lower() for part in parts)

    global _physical_cache
    cache = _physical_cache
    if cache is None or cache[0] is not schema or cache[1] != dialect:
        tables: dict[tuple[str, ...], TableDef | None] = {}
        for table in schema.tables:
            if key := identity(table.name):
                tables[key] = None if key in tables else table
        cache = _physical_cache = (schema, dialect, tables)
    return cache[2].get(identity(relation))


@lru_cache(maxsize=1)
def _projected_columns(index: DbtIndex, native: _Identity[SchemaContext], dialect: str):
    # Analyze immutable upstream text once per resource/snapshot, including
    # renamed columns and static ref chains. Never infer a physical name from a ref.
    schema = _BoundSchema(native=native.value)

    @lru_cache(maxsize=32)
    def columns(key: str) -> tuple[tuple[ColumnDef, ...], bool]:
        shape = _Analysis(index, dialect, schema).resource(index.resources[key])
        return tuple(field.column for field in shape.fields), shape.complete

    return columns


def _resource_table(index: DbtIndex, resource: DbtResource, schema: SchemaContext, dialect: str) -> TableDef:
    physical = _physical_table(schema, resource.relation, dialect)
    relation = resource.relation
    if physical is None and resource.artifact_relation:
        physical = _physical_table(schema, resource.artifact_relation, dialect)
        if physical is not None or not relation:
            relation = resource.artifact_relation
    key = (lambda name: name) if dialect == "postgres" else str.lower
    physical_by_key = {key(col.name): col for col in physical.columns} if physical else {}
    columns: dict[str, ColumnDef] = {}
    if resource.path.lower().endswith(".sql"):
        try:
            sql = index.read(resource.path)  # DbtIndex.read is snapshot-only.
        except DbtError:
            sql = ""
        projected: tuple[ColumnDef, ...] = ()
        proj_complete = False
        if sql and len(sql) <= _MAX_CHARS:
            projected, proj_complete = _projected_columns(index, _Identity(schema), dialect)(resource.key)
        if proj_complete:
            # Complete static projection is authoritative for authored column names.
            for column in projected:
                name = key(column.name)
                cached = physical_by_key.get(name)
                if cached is not None and not column.type and cached.type:
                    column = replace(column, type=cached.type)
                columns[name] = column
            for declared in resource.columns:
                name = key(declared.name)
                if name in columns:
                    existing = columns[name]
                    columns[name] = ColumnDef(existing.name, existing.type or declared.type,
                                              declared.doc or existing.doc, existing.values)
        else:
            if physical:
                columns = dict(physical_by_key)
            for declared in resource.columns:
                name = key(declared.name)
                cached = columns.get(name)
                columns[name] = (ColumnDef(cached.name, declared.type or cached.type,
                                           declared.doc or cached.doc, cached.values) if cached else declared)
            for column in projected:
                name = key(column.name)
                existing = columns.get(name)
                if existing is None or not existing.type and column.type:
                    columns[name] = replace(existing, type=column.type) if existing else column
            if sql and len(sql) <= _MAX_CHARS:
                # Keep explicit names even in an incomplete draft that the full
                # offline parser cannot resolve; these carry no guessed type.
                for name in _projection(sql, dialect):
                    columns.setdefault(key(name), ColumnDef(name, ""))
    else:
        if physical:
            columns = dict(physical_by_key)
        for declared in resource.columns:
            name = key(declared.name)
            cached = columns.get(name)
            columns[name] = (ColumnDef(cached.name, declared.type or cached.type,
                                       declared.doc or cached.doc, cached.values) if cached else declared)
    # Use the real table identity for FK/lineage metadata, never the shadow
    # identifier. A logical dbt name alone is not a physical SQL table name.
    return TableDef(physical.name if physical else relation or "", resource.label, tuple(columns.values()))


def complete_dbt_sql(index: DbtIndex | None, document: str, offset: int, schema: SchemaContext,
                     *, dialect: str, manual: bool, qualify_columns: bool = True,
                     auto_cte_from: bool = False, path: str = "",
                     style: CompletionStyle | None = None) -> Completion | None:
    """Complete the SQL outside template tags using only the two supplied snapshots."""
    if not 0 <= offset <= len(document):
        return None
    blocked = Completion(Context(offset, offset, blocked=True))
    if len(document) > _MAX_CHARS:
        return replace(blocked, hint='Select a smaller query in a separate Page for offline completion.' if manual else '')
    dialect = dialect_name(dialect)
    if command_span(document, offset, dialect=dialect) is not None:
        return None
    tagged = _JINJA_OPEN.search(document) is not None
    join_hint = JOIN_HINT.search(document, 0, offset) is not None
    if join_hint:
        if (joined := _join_relations(index, document, offset, schema, dialect, style=style)) is not None:
            if manual and index is None:
                return replace(joined, hint='Open or refresh the dbt project to include refs and sources.')
            if manual and not joined.items:
                return replace(joined, hint='No matching relations. Check the prefix and the selected dbt project.')
            return joined
    if not tagged:
        return None  # No template, no proven dbt edit: retain the ordinary native menu.

    # A fresh family absent from the authored SQL cannot collide with an alias
    # or CTE, even one deliberately named like one of our parser identifiers.
    occupied = set(re.findall(r"_d([0-9a-f]+)_", document.casefold()))
    family = next(f"{i:x}" for i in count() if f"{i:x}" not in occupied)
    prefix = f"_d{family}_"
    bindings: dict[str, TableDef] = {}
    markers: dict[str | None, str] = {}
    qualifiers: dict[str, str] = {}

    own = index.for_path(path) if index is not None and path else ()
    own_resource = own[0] if len(own) == 1 else None

    def bind(tag: _Tag) -> str:
        if _empty_config(document, tag):
            return ''
        resource = None
        if index is not None:
            call = next((c for c in _calls((tag,)) if c.standalone and not c.dynamic), None)
            if call:
                resource = index.resolve(call.kind, call.args, call.kwargs)
            elif (own_resource is not None and len(tag.tokens) == 1 and tag.tokens[0].text == "this"
                  and tag.closed and not tag.broken):
                physical = _physical_table(schema, own_resource.relation or own_resource.artifact_relation, dialect)
                if physical is not None:
                    key = f"__this__:{own_resource.key}"
                    if key not in markers:
                        marker = markers[key] = prefix + f"{len(markers):x}"
                        bindings[marker] = TableDef(physical.name, own_resource.label, physical.columns)
                    qualifiers.setdefault(markers[key], document[tag.start:tag.end])
                    return markers[key]
        key = resource.key if resource else None
        if key not in markers:
            marker = markers[key] = prefix + f"{len(markers):x}"
            bindings[marker] = (_resource_table(index, resource, schema, dialect)
                                if resource and index is not None else TableDef(""))
        if resource:
            qualifiers.setdefault(markers[key], document[tag.start:tag.end])
        marker = markers[key]
        if resource is None and _pad(document[tag.start:tag.end], marker) is None:
            return "0"
        return marker

    # Analyze each reachable SQL scope independently. An edit must have the
    # same meaning and replacement span on every path; never render conditions.
    agreed = None
    conditional = '{%' in document
    for path in _join_paths(document, offset) if conditional else (document,):
        qualifiers.clear()
        projected = _shadow(path, dialect, bind=bind)
        if projected is None:
            agreed = None
            break
        proposal = _complete_shadow(document, path, projected, offset, schema, dialect, manual, qualify_columns,
                                    auto_cte_from, join_hint, prefix, bindings, qualifiers, style=style)
        if agreed is None:
            agreed = proposal
        elif agreed.context != proposal.context:
            agreed = None
            break
        else:
            allowed = set(proposal.items)
            agreed = replace(agreed, items=tuple(i for i in agreed.items if i in allowed),
                             signature=agreed.signature if agreed.signature == proposal.signature else None,
                             hint=agreed.hint if agreed.hint == proposal.hint else '')
    if agreed is None or not (agreed.items or agreed.signature or agreed.hint):
        result = agreed or blocked
        if manual:
            if agreed is None:
                return replace(result, hint='Cannot determine the SQL scope across this template. Complete the block or use a simpler query.')
            return replace(result, hint='No matching SQL suggestions here. Check the alias, prefix and available columns.')
        return result
    return agreed


def _complete_shadow(document: str, path: str, projected: tuple[str, tuple[tuple[int, int], ...]],
                     offset: int, schema: SchemaContext, dialect: str, manual: bool, qualify_columns: bool,
                     auto_cte_from: bool, join_hint: bool, prefix: str, bindings: dict[str, TableDef],
                     qualifiers: dict[str, str], *, style: CompletionStyle | None = None) -> Completion:
    text, spans = projected
    blocked = Completion(Context(offset, offset, blocked=True))
    if any(a <= offset < b for a, b in spans):
        return blocked
    result = complete(text, offset, _BoundSchema(native=schema, bindings=bindings), dialect=dialect,
                      manual=manual, auto_from=False, auto_cte_from=auto_cte_from, qualify_columns=qualify_columns,
                      infer_join_keys=True, style=style)
    context = result.context
    if join_hint and context.clause not in {'after_join', 'after_from'}:
        return blocked  # A filled or unproven JOIN is not a native table-name gap either.
    private_qualifier = prefix in context.qualifier.casefold()
    if (context.blocked or context.literal or private_qualifier and context.join_equality is None
            or any(context.start < b and a < context.end for a, b in spans)):
        return blocked
    owner = None
    if context.qualifier and not private_qualifier:
        parts = relation_parts(context.qualifier.strip(), dialect=dialect)
        if parts:
            for relation in context.relations:
                if relation_parts(relation.reference, dialect=dialect) == parts:
                    if owner is not None:
                        return replace(blocked, hint='Ambiguous qualifier. Give the joined relations distinct aliases.')
                    owner = relation
    if context.clause == "after_join":
        if not context.join_left or context.join_target is None:
            return blocked
        suffix = _following(document, context.end)
        if suffix.startswith("(") or not _template_allows_tail(suffix, predicate=True):
            return blocked
    if private_qualifier:
        # The RHS may spell the same resolved resource differently from FROM.
        span = next(((a, b) for a, b in reversed(spans) if b <= context.start), None)
        if span and document[span[1]:context.start].strip() == ".":
            qualifiers[context.qualifier.strip()] = document[span[0]:span[1]]
    qualifier_pattern = rf"(?<![\w$]){prefix}[0-9a-f]+(?=\.)"

    def authored(match: re.Match[str]) -> str:
        text = match.group(0)
        return qualifiers.get(text, text)

    items = []
    for item in result.items:
        start = context.start if item.start is None else item.start
        end = context.end if item.end is None else item.end
        if any(start < b and a < end for a, b in spans) or path is not document and path[start:end] != document[start:end]:
            continue
        if item.kind == "expansion" or (context.group_expressions and item.kind == "snippet"
                                         and item.label.upper().startswith("GROUP BY ALL")):
            # A dbt properties column list is not an exhaustive projection.
            continue
        insert, detail = item.insert, item.detail
        label = item.label
        if qualifiers and (item.kind == "join" or private_qualifier) and (prefix in insert or prefix in label):
            # A same-type RHS is a column edit; a cast is a join edit.
            insert, label = re.sub(qualifier_pattern, authored, insert), re.sub(qualifier_pattern, authored, label)
        if start == offset and offset and document[offset - 1] == "}" and insert.upper().startswith(("ON", "USING")):
            insert = " " + insert
        if item.kind == "column":
            if prefix not in item.label.casefold():
                insert, _ = _unqualify_shadow_column(insert, bindings)
            if prefix in detail.casefold():
                for marker, table in bindings.items():
                    detail = detail.replace(marker, table.doc)
        if any(prefix in value.casefold() for value in (label, insert, detail, item.documentation)):
            continue
        if (label, insert, detail) != (item.label, item.insert, item.detail):
            item = replace(item, label=label, insert=insert, detail=detail)
        if path is not document:
            item = replace(item, start=start, end=end)
        items.append(item)
    # Parser relation/lineage objects may contain private marker names. Only
    # publish facts about the authored caret and its edit, not the shadow scope.
    editor = Context(context.start, context.end, context.token, "" if private_qualifier else context.qualifier,
                     context.quote, context.clause,
                     statement_start=context.statement_start, statement_end=context.statement_end)
    hint = result.hint
    if not items and context.qualifier and not private_qualifier:
        if owner is None:
            hint = 'Unknown qualifier here. Use a relation alias visible at this JOIN or query location.'
        elif not owner.fields:
            hint = 'No offline columns for this alias. Check the ref or source, declare upstream columns, or refresh catalog metadata.'
        elif manual:
            hint = 'No matching columns for this alias. Try a shorter column prefix.'
    elif (manual and context.clause == 'after_join' and items and not any(i.kind == 'join' for i in items)
          and context.join_target is not None
          and (not context.join_target.fields or not any(r.fields for r in context.join_left))):
        hint = 'No offline join keys for these inputs. Enter the predicate or supply upstream column metadata.'
    elif manual and not items and hint == 'Cached metadata only':
        hint = 'No matching columns or SQL suggestions. Check the prefix and refresh project or catalog metadata.'
    return Completion(editor, tuple(items), result.signature, hint)
