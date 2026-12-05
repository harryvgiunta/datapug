import sqlite3

import duckdb
import pytest
from sqlglot import parse, parse_one

from datapug.dml_diagnostics import dml_binding_problems
from datapug.sql import ColumnDef, RoutineDef, SchemaContext, TableDef


CATALOG = SchemaContext(tables=(
    TableDef('items', columns=(ColumnDef('id', 'integer'), ColumnDef('note', 'text'))),
    TableDef('updates', columns=(ColumnDef('id', 'integer'), ColumnDef('value', 'text'))),
))


def marked(sql, dialect='postgres', schema=CATALOG):
    problems = dml_binding_problems(parse_one(sql, read=dialect), dialect, schema)
    return [sql[start:end] for start, end, _ in sorted(problems)]


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_update_from_qualifiers_and_target_fields(dialect):
    sql = 'update items as t set typo=s.value from updates as s where x.id=t.id and s.missing=0'
    assert marked(sql, dialect) == ['typo', 'x', 'missing']
    assert marked('update items as t set note=s.value from updates as s where t.id=s.id', dialect) == []
    assert marked('update items as t set note=items.note', dialect) == ['items']
    assert marked('update items set note=absent where nonexistent=1', dialect) == ['absent', 'nonexistent']


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb'])
def test_delete_using(dialect):
    sql = 'delete from items t using updates s where s.id=t.id and s.typo=bad.id returning t.id'
    assert marked(sql, dialect) == ['typo', 'bad']


@pytest.mark.parametrize('dialect', ['postgres', 'sqlite', 'duckdb'])
def test_upsert_and_returning_have_different_namespaces(dialect):
    sql = ('insert into items (id,note) values (1,\'x\') on conflict(id) do update '
           'set note=excluded.note where items.id=excluded.id returning items.id')
    assert marked(sql, dialect) == []
    assert marked(sql.replace('note) values', 'absent) values').replace('excluded.note', 'excluded.bad')
                  .replace('returning items.id', 'returning excluded.id'), dialect) == ['absent', 'bad', 'excluded']
    assert marked(sql.replace('conflict(id)', 'conflict(unknown_key)'), dialect) == ['unknown_key']


def test_old_new_are_returning_rows_not_where_rows():
    sql = 'update items as t set note=t.note where old.id=t.id returning old.note, new.wrong'
    assert marked(sql) == ['old', 'wrong']
    assert marked('delete from items as old where old.id=3 returning new.id') == []
    assert marked('delete from items returning old.id', 'sqlite') == ['old']


def test_cte_hides_physical_source_but_not_mutation_target():
    sql = ('with items as (select 1 as source_only) update items as t set note=s.source_only '
           'from items as s where s.id=t.id and t.source_only=1')
    assert marked(sql) == ['id', 'source_only']
    # Merely declaring a CTE does not put its range variable in UPDATE's scope.
    assert marked('with c as (select 1 as id) update items set id=c.id') == ['c']


def test_correlated_select_inherits_target_and_shadows_locally():
    sql = ('delete from items as t where exists (select 1 from updates as u '
           'where u.id=t.id and x.id=2 and u.bad=3)')
    assert marked(sql) == ['x', 'bad']
    assert marked('update items as t set note=(select t.value from updates as t)') == []
    assert marked('update items as t set note=(select t.note from updates as t)') == ['note']
    assert marked('update items as t set id=(with inner_q as (select t.id) select * from inner_q)') == []


def test_unknown_catalog_does_not_hide_missing_range_variables():
    sql = 'update items t set unknown=s.unknown from updates s where x.id=t.id'
    assert marked(sql, schema=SchemaContext()) == ['x']
    foreign = SchemaContext((TableDef('unsearched.items', columns=(ColumnDef('only_remote', 'text'),)),),
                            default_schema='public')
    assert marked('update items t set missing=t.unlisted', schema=foreign) == []
    assert marked('update unsearched.items t set missing=t.unlisted', schema=foreign) == ['missing', 'unlisted']


@pytest.mark.parametrize('dialect, expected', [('postgres', ['"a"', 'mixed']), ('sqlite', []), ('duckdb', [])])
def test_quoted_identifiers_respect_source_case(dialect, expected):
    catalog = SchemaContext((TableDef('"My Table"', columns=(ColumnDef('Mixed', 'text'),)),))
    sql = 'update "My Table" as "A" set "Mixed"="a"."Mixed" where "A".mixed is not null'
    assert marked(sql, dialect, catalog) == expected


def test_command_offsets_remain_absolute_with_crlf_comments_and_unicode():
    sql = 'select 1;\r\n/* \N{SNOWMAN} */ update items t set note=\'ghost.note\' where "bad""alias".id=t.id;'
    _, statement = parse(sql, read='postgres')
    start, end, message = next(dml_binding_problems(statement, 'postgres', SchemaContext()))
    assert (start, end) == (sql.index('"bad'), sql.index('.id'))
    assert 'alias' in message


def test_non_column_constructs_and_composite_assignments():
    sql = ('update items as t set note=pg_catalog.lower(cast(t.note as pg_catalog.text)) '
           'collate pg_catalog."C" where t.ctid is not null returning \'ghost.typo\'')
    assert marked(sql) == []
    sql = 'update items set note.part=\'x\', missing.part=\'y\''
    assert marked(sql) == ['missing']
    catalog = SchemaContext(CATALOG.tables, routines=(RoutineDef('public.display_label', ('items',)),))
    assert marked('update items t set note=t.display_label', schema=catalog) == []


def test_postgres_merge_branch_visibility():
    sql = ('merge into items t using updates s on t.id=s.id '
           'when matched then update set note=s.value '
           'when not matched then insert (id,note) values (s.id,t.note) '
           'when not matched by source and s.id=0 then delete returning old.id, new.note')
    assert marked(sql) == ['t', 's']


def test_duckdb_struct_and_unknown_fields_are_not_missing_qualifiers():
    schema = SchemaContext((TableDef('items', columns=(ColumnDef('payload', 'STRUCT(id INT)'),
                                                       ColumnDef('id', 'int'))),))
    assert marked('update items as t set id=payload.id', 'duckdb', schema) == []
    assert marked('update items as t set id=payload.id', 'duckdb', SchemaContext()) == []


def test_sqlite_accepts_physical_returning_name_and_double_quoted_string():
    sql = 'update items as t set note="fallback" where t.id=1 returning items.note'
    with sqlite3.connect(':memory:') as db:
        db.execute('create table items(id integer, note text)')
        db.execute("insert into items values (1, 'before')")
        assert db.execute(sql).fetchall() == [('fallback',)]
    assert marked(sql, 'sqlite') == []


def test_duckdb_merge_validated_by_engine():
    sql = ('merge into items as t using updates as s on t.id=s.id '
           'when matched then update set note=s.value '
           'when not matched then insert (id,note) values(s.id,s.value) returning merge_action')
    with duckdb.connect() as db:
        db.execute('create table items(id int, note varchar)')
        db.execute("create table updates as select 1 as id, 'one' as value")
        assert db.execute(sql).fetchall() == [('INSERT',)]
    assert marked(sql, 'duckdb') == []
    assert marked(sql.replace('note=s.value', 'note=bad.value'), 'duckdb') == ['bad']
