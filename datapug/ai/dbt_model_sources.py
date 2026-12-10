"""Infer only the inputs of the proposed model; never evaluate a query or template."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

from sqlglot import Dialect, exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from datapug.ai.dbt_models import SQL_BLOCK
from datapug.dbt import DbtError
from datapug.dbt_analysis import _OpaqueCommand, _editor_parser, _shadow_sql, _span
from datapug.dbt_index import DbtIndex, template_calls
from datapug.dbt_source_edits import MissingSource
from datapug.sql import relation_parts


@dataclass(frozen=True)
class _Site:
    start: int
    end: int
    parts: tuple[str, ...]
    call: str = ''


def _sites(sql: str, dialect: str) -> list[_Site]:
    calls = [c for c in template_calls(sql) if not c.dynamic and (c.kind == 'source' or len(c.args) == 1 and not c.kwargs)]
    # A literal dependency still exists in Jinja control flow even when the SQL
    # grammar cannot be parsed without rendering. Keep its spelling unless remapping it.
    sites = [_Site(c.start, c.end, c.args, c.kind) for c in calls]
    shadow, _, error = _shadow_sql(None, sql, None, None)
    if shadow is None or error:
        return sites
    native = shadow.text
    grammar = Dialect.get_or_raise({'d1': 'sqlite', 'postgresql': 'postgres'}.get(dialect, dialect))
    try:
        tokens = grammar.tokenize(native)
        if len(tokens) > 12000:
            return sites
        trees = _editor_parser(grammar.parser_class)(dialect=grammar).parse(tokens, native)
        if len(trees) != 1 or not isinstance(trees[0], exp.Query):
            return sites
        for scope in traverse_scope(trees[0]):
            for table in scope.tables:
                parts = table.parts
                if not 1 <= len(parts) <= 2 or not all(isinstance(p, exp.Identifier) for p in parts):
                    continue
                if not table.db and any(name.casefold() == table.name.casefold() for name in scope.cte_sources):
                    continue
                first, last = _span(parts[0]), _span(parts[-1])
                if not first or not last:
                    continue
                start, end = shadow.span(first[0], last[1])
                if sql.startswith(('{{', '{%', '.'), end) or start and sql[start - 1] in '}.':
                    continue  # A dynamic prefix/suffix is not evidence for its literal fragment.
                spelling = sql[start:end]
                names = relation_parts(spelling, dialect=dialect)
                if not names or len(names) != len(parts) or '/*' in spelling or '--' in spelling:
                    continue  # Never replace a partial/dynamic relation, or erase a comment.
                sites.append(_Site(start, end, names))
    except (SqlglotError, _OpaqueCommand, RecursionError):
        return sites[:len(calls)]
    return sorted(sites, key=lambda s: s.start)


def sample_queries(request: str) -> tuple[str, ...]:
    fenced = SQL_BLOCK.findall(request)
    if fenced:
        return tuple(fenced)
    # Accept a query pasted after the directive, not relation-looking prose.
    head = re.search(r'(?:^|\n|:\s*)(\s*(?:select|with)\b)', request, re.I)
    if not head:
        return ()
    return (request[head.start(1):].split(';\n', 1)[0],)


@dataclass(frozen=True)
class ModelInputs:
    sql: str
    sites: tuple[_Site, ...]
    sample: dict[str, set[tuple[str, ...]]]

    @classmethod
    def parse(cls, sql: str, request: str, dialect: str, *, reference_sql: str = '') -> ModelInputs:
        sites = tuple(_sites(sql, dialect))
        sample = defaultdict(set)
        if any(s.call or len(s.parts) == 1 for s in sites):
            for query in sample_queries(request) or ((reference_sql,) if reference_sql else ()):
                for site in _sites(query, dialect):
                    if not site.call and len(site.parts) == 2:
                        sample[site.parts[1]].add(site.parts)
        return cls(sql, tuple(s for s in sites if s.call != 'ref' or s.parts[0] in sample), dict(sample))

    def resolve(self, index: DbtIndex, model_name: str) -> dict[_Site, MissingSource | str]:
        resolved = {}
        known_refs = {r.name for r in index.resources.values() if r.kind in {'model', 'seed', 'snapshot'}}
        for site in self.sites:
            parts = site.parts
            evidence = self.sample.get(parts[-1], set())
            if len(evidence) > 1 and len(parts) == 1 and parts[0] not in known_refs:
                raise DbtError(f'The sample uses {parts[0]!r} in multiple schemas. Specify its exact source before applying.')
            if site.call == 'source':
                assert len(parts) == 2
                if len(evidence) > 1 and parts not in evidence and index.missing_source(*parts):
                    raise DbtError(f'The sample uses {parts[-1]!r} in multiple schemas. Specify its exact source before applying.')
                if index.missing_source(*parts) and (parts in evidence or len(evidence) == 1):
                    resolved[site] = MissingSource(*(parts if parts in evidence else next(iter(evidence))), physical=True)
                else:
                    resolved[site] = MissingSource(parts[0], parts[1])
            elif site.call == 'ref':
                if parts[0] not in known_refs and len(evidence) == 1:
                    resolved[site] = MissingSource(*next(iter(evidence)), physical=True)
            elif len(parts) == 2:
                resolved[site] = MissingSource(*parts, physical=True)
            elif parts[0] in known_refs and parts[0] != model_name:
                if ref := index.resolve('ref', parts, {}):
                    resolved[site] = '{{ ref(' + repr(ref.name) + ') }}'
            elif len(evidence) == 1:
                resolved[site] = MissingSource(*next(iter(evidence)), physical=True)
        return resolved

    def rewrite(self, resolved: dict[_Site, MissingSource | str], names: dict[MissingSource, tuple[str, str]]) -> str:
        parts, pos = [], 0
        for site, binding in resolved.items():
            if isinstance(binding, str):
                expression = binding
            else:
                if binding not in names and site.call:
                    raise DbtError(f'{binding.group}.{binding.table} may be a project model output; specify its exact ref().')
                if binding not in names or site.call == 'source' and names[binding] == site.parts:
                    continue
                group, table = names[binding]
                expression = f'source({group!r}, {table!r})'
                if not site.call:
                    expression = '{{ ' + expression + ' }}'
            parts.extend((self.sql[pos:site.start], expression))
            pos = site.end
        if not parts:
            return self.sql
        parts.append(self.sql[pos:])
        sql = ''.join(parts)
        if len(sql) > 64_000:
            raise DbtError('The proposed model and its source expressions exceed the 64,000 character limit.')
        return sql
