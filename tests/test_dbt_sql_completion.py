"""Boundary cases for projecting draft dbt SQL into native editor scopes."""
from __future__ import annotations

import asyncio

import pytest

from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug.sql import ColumnDef, ForeignKey, SchemaContext, TableDef
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_completion import complete_dbt_sql
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import manifest, node, project, put
from tests.test_dbt_workspace import open_home, workspace

pytestmark = pytest.mark.intellisense


@pytest.fixture
def index(tmp_path):
    root = project(tmp_path)
    put(root, 'models/sources.yml', '''sources:
  - name: logical
    schema: main
    tables: [{name: orders, identifier: physical}]
  - name: archive
    schema: elsewhere
    tables: [{name: orders, identifier: physical}]
''')
    path = put(root, 'models/model.sql', 'select 1 as model_key')
    snapshot = DbtIndex(DbtFiles(root), {}, include_artifact=False)
    path.unlink()  # The editor projection may use only the indexed version.
    return snapshot


def at(index, sql, schema, dialect='postgres', **options):
    before, after = sql.split('|')
    return complete_dbt_sql(index, before + after, len(before), schema, dialect=dialect, manual=True, **options)


def table(name, *columns):
    return TableDef(name, columns=tuple(ColumnDef(col, 'integer') for col in columns))


@pytest.mark.parametrize(('dialect', 'default'), [('duckdb', 'main'), ('d1', None)])
def test_default_namespace_is_not_a_bare_name_fallback(index, dialect, default):
    sql = "select * from {{ source('logical', 'orders') }} x where x.|"
    base = table('"physical"', 'id')
    foreign = table('other.physical', 'unrelated')
    def columns(query, tables):
        schema = SchemaContext(tables, default_schema=default)
        return [item.label for item in at(index, query, schema, dialect).items if item.kind == 'column']

    assert columns(sql, (base, foreign)) == ['x.id']
    assert not columns(sql.replace('logical', 'archive'), (base,))
    assert not columns(sql, (foreign,))
    assert not columns(sql, (base, table('main.physical', 'ambiguous')))


def test_nested_scope_and_quoted_mid_token_edit_keep_the_authored_suffix(index):
    sql = ('WITH q AS (SELECT s."Native ID" FROM {{\r\n source(\'logical\', \'orders\')\r\n}} s)\r\n'
           'SELECT * FROM (SELECT * FROM q) AS "with spaces"\r\n'
           'JOIN {{ ref(\'demo\', \'model\') }} y ON "with spaces"."Na|stale"\r\nWHERE y.model_key > 0')
    schema = SchemaContext((table('main.physical', 'Native ID'), table('logical.orders', 'decoy')))
    result = at(index, sql, schema)
    item, = [item for item in result.items if item.kind == 'column']
    assert item.label == '"with spaces".Native ID'
    doc = sql.replace('|', '')
    assert doc[result.context.start:result.context.end] == '"Nastale"'
    assert doc[:result.context.start] + item.insert + doc[result.context.end:] == sql.replace('"Na|stale"', '"Native ID"')
    result = at(index, sql.replace('"with spaces"."Na|stale"', 'y.|'), schema)
    assert [item.label for item in result.items if item.kind == 'column'] == ['y.model_key']


@pytest.mark.parametrize('relation', ["ref('missing')", "ref('other', 'model')", "ref('model', v=2)",
                                      "ref(var('model'))", "source('logical', var('orders'))"])
def test_unresolved_relations_never_inherit_a_neighbor_or_pool(index, relation):
    sql = "select * from {{ ref('model') }} x join {{ " + relation + ' }} y on y.|'
    schema = SchemaContext((table('model', 'model_key'), table('y', 'wrong')))
    result = at(index, sql, schema)
    assert not [item for item in result.items if item.kind == 'column']


def test_partial_projection_cannot_rewrite_star_through_a_cte(index):
    sql = "with q as (select * from {{ ref('model') }}) select q.*| from q"
    # Explicitly projected names are usable hints, not proof that the upstream
    # draft, its dependencies, and its effective materialization are complete.
    result = at(index, sql, SchemaContext())
    assert not result.items


def test_cte_wildcard_adds_only_the_authored_source(index):
    sql = "with picked as (select * from {{ ref('model') }}) select picked.*|"
    result = at(index, sql, SchemaContext(), auto_cte_from=True)
    item, = result.items
    assert item.label == 'picked.*'
    document = sql.replace('|', '')
    assert document[:item.start] + item.insert + document[result.context.end:] == (
        "with picked as (select * from {{ ref('model') }}) select p.* FROM picked AS p")
    result = at(index, sql, SchemaContext(), auto_cte_from=False)
    assert result.items[0].label == 'FROM'


def test_unaliased_source_projection_requires_authored_comma(index):
    sql = "select id, | from {{ source('logical', 'orders') }}"
    result = at(index, sql, SchemaContext((table('main.physical', 'id', 'label'),)))
    item = next(item for item in result.items if item.kind == 'column' and item.label == 'label')
    assert not any(item.kind == 'column' and item.label == 'id' for item in result.items)
    document = sql.replace('|', '')
    start = result.context.start if item.start is None else item.start
    end = result.context.end if item.end is None else item.end
    edited = document[:start] + item.insert + document[end:]
    assert edited == "select id, label from {{ source('logical', 'orders') }}"
    assert start + len(item.insert) - item.cursor_back == len('select id, label')


def applied(sql, result, item):
    document = sql.replace('|', '')
    start = result.context.start if item.start is None else item.start
    end = result.context.end if item.end is None else item.end
    return document[:start] + item.insert + document[end:]


@pytest.mark.parametrize(('alias', 'qualifier'), [('', "{{ ref('model') }}"), (' m', 'm'),
                                                  (' o', 'o'), (' AS "New Rows"', '"New Rows"')])
def test_join_after_authored_ref_uses_projection_and_preserves_alias(index, alias, qualifier):
    base = "SELECT * FROM local_input a LEFT JOIN {{ ref('model') }}" + alias
    sql = base + '|'
    result = at(index, sql, SchemaContext((table('local_input', 'model_key', 'another_int'),)))
    joins = [item for item in result.items if item.kind == 'join']
    assert any(applied(sql, result, item) == base + ' ON a.model_key = ' + qualifier + '.model_key' for item in joins)
    assert all('another_int' not in item.label and '_d0_' not in repr(item) for item in joins)


def test_same_type_join_rhs_keeps_authored_ref_qualifier(index):
    ref = "{{ ref('model') }}"
    rhs = '{{ref("model")}}'
    sql = f"SELECT * FROM local_input a JOIN {ref} ON a.model_key = {rhs}.|"
    result = at(index, sql, SchemaContext((table('local_input', 'model_key'),)))
    item, = [item for item in result.items if item.label == rhs + '.model_key']
    assert item.kind == 'column' and applied(sql, result, item) == sql.replace('|', 'model_key')


@pytest.mark.parametrize('suffix', ['|', ' ON |'])
def test_comma_source_is_not_an_inferred_join_operand(index, suffix):
    sql = "SELECT * FROM unrelated x, local_input a JOIN {{ ref('model') }} m" + suffix
    result = at(index, sql, SchemaContext((table('unrelated', 'model_key'), table('local_input', 'id'))))
    joins = [item for item in result.items if item.kind == 'join']
    assert joins and all('a.id = m.model_key' in item.insert for item in joins)


@pytest.mark.parametrize('suffix', [' O|', ' ON|', ' ON |', ' ON a.model_key|', ' ON a.model_key =|',
                                    ' ON a.model_key = m.|', ' ON a.model_key = m.model_key|'])
def test_join_cast_edits_work_through_typed_equality(index, suffix):
    base = "SELECT * FROM local_input a LEFT JOIN {{ ref('model') }} AS m"
    sql = base + suffix
    schema = SchemaContext((TableDef('local_input', columns=(ColumnDef('model_key', 'text'),)),))
    result = at(index, sql, schema)
    if suffix == ' ON |':
        assert result.items[0].insert == 'm.'
        edit = next(item for item in result.items if item.kind == 'join')
    else:
        edit = result.items[0]
    assert applied(sql, result, edit) == base + ' ON a.model_key = m.model_key::text'


@pytest.mark.parametrize('operand', ['', 'true AND '])
def test_join_operand_prefers_current_ref_without_overriding_a_qualifier(index, operand):
    head = ("SELECT * FROM first_input z_base LEFT JOIN prior_input a_old ON true "
            "LEFT JOIN {{ ref('model') }} AS zz_new ON " + operand)
    tail = ' LEFT JOIN first_input a_future ON true'
    schema = SchemaContext((table('first_input', 'model_key'), table('prior_input', 'model_key')))
    for marked, edit in [('|', 'zz_new.'), ('zz|', 'zz_new.'), ('mo|', 'zz_new.model_key'),
                         ('a_old.mo|', 'a_old.model_key'), ('zz|.model_key', 'zz_new.model_key')]:
        sql = head + marked + tail
        result = at(index, sql, schema)
        assert applied(sql, result, result.items[0]) == head + edit + tail
        assert not any('a_future' in item.insert for item in result.items)


@pytest.mark.parametrize('base_type, winner', [('int4', 'z_base'), ('text', 'b_prior'), ('', 'b_prior')])
@pytest.mark.parametrize('operand', ['zz_new.model_key|', 'zz_new.model_key = |', 'zz_new.model_key = mo|'])
def test_chosen_key_prefers_exact_type_then_from_order(index, base_type, winner, operand):
    sql = ("SELECT * FROM first_input z_base LEFT JOIN prior b_prior ON true LEFT JOIN prior a_later ON true "
           "LEFT JOIN {{ ref('model') }} AS zz_new ON " + operand)
    schema = SchemaContext((TableDef('first_input', columns=(ColumnDef('model_key', base_type),)),
                            table('prior', 'model_key', 'other_int')))
    result = at(index, sql, schema)
    assert applied(sql, result, result.items[0]) == sql[:sql.rindex(' ON ')] + (
        f' ON zz_new.model_key = {winner}.model_key')


@pytest.mark.parametrize(('dialect', 'dtype', 'cast'), [('postgres', 'varchar(12)', '::integer'),
                                                       ('duckdb', 'VARCHAR', '::integer'), ('d1', 'text', ''),
                                                       ('postgres', '', ''), ('postgres', 'integer[]', '')])
def test_completed_join_cast_requires_opposite_known_scalar_fields(index, dialect, dtype, cast):
    base = "SELECT * FROM local_input a LEFT JOIN {{ ref('model') }} AS m ON m.model_key = a.company_code"
    schema = SchemaContext((TableDef('local_input', columns=(ColumnDef('company_code', dtype),)),))
    result = at(index, base + ' |', schema, dialect)
    casts = [item for item in result.items if item.insert.startswith('::')]
    assert [applied(base + ' |', result, item) for item in casts] == ([base + cast + ' '] if cast else [])


def test_manifest_ref_fk_wins_and_keeps_composite_pairs(tmp_path):
    root = project(tmp_path)
    put(root, 'models/local.sql', 'select 1 as id')
    manifest(root, {'model.demo.local': node('local'), 'model.pkg.parent': node('parent', 'physical.parent',
                                                                                package_name='pkg')})
    index = DbtIndex(DbtFiles(root), {})
    schema = SchemaContext((table('physical.parent', 'tenant', 'id'), TableDef('child', columns=(
        ColumnDef('tenant', 'integer'), ColumnDef('parent_id', 'integer'), ColumnDef('id', 'integer')),
        foreign_keys=(ForeignKey(('tenant', 'parent_id'), 'physical.parent', ('tenant', 'id')),))))
    sql = '''SELECT * FROM child c LEFT JOIN {{ ref('pkg', 'parent') }} AS "P"|'''
    result = at(index, sql, schema)
    joins = [item for item in result.items if item.kind == 'join']
    assert [applied(sql, result, item) for item in joins] == [
        sql[:-1] + ' ON c.tenant = "P".tenant AND c.parent_id = "P".id']


def test_type_only_candidates_are_bounded_and_prefer_key_like_names(index):
    schema = SchemaContext((table('wide', *(f'column_{n}' for n in range(50)), 'customer_id'),))
    sql = "SELECT * FROM wide w JOIN {{ ref('model') }} AS m|"
    result = at(index, sql, schema)
    joins = [item for item in result.items if item.kind == 'join']
    assert 0 < len(joins) <= 8
    assert applied(sql, result, joins[0]).endswith(' ON w.customer_id = m.model_key')


@pytest.mark.parametrize('expression', ["ref(var('model'))", "ref('absent')", "'model' ~ ''"])
def test_unknown_join_binding_never_gets_inferred_keys(index, expression):
    sql = "SELECT * FROM local_input a JOIN {{ " + expression + ' }} AS m|'
    # A real native table of the same name must not stand in for a dbt binding.
    result = at(index, sql, SchemaContext((table('local_input', 'id'), table('model', 'id'))))
    assert not any(item.kind == 'join' for item in result.items)


@pytest.mark.parametrize('comparison', ['a.a_id = a.label|', 'a.a_id + a.a_id = m.model_key|',
                                        'a.label = m.model_key|::text', 'a.label = m.missing|'])
def test_do_not_cast_unbound_existing_cast_or_same_side_expression(index, comparison):
    sql = "SELECT * FROM local_input a JOIN {{ ref('model') }} AS m ON " + comparison
    schema = SchemaContext((TableDef('local_input', columns=(ColumnDef('a_id', 'integer'), ColumnDef('label', 'text'))),))
    assert not any('::' in item.insert for item in at(index, sql, schema).items)


def test_accept_joined_ref_immediately_offers_on_before_where(tmp_path):
    home = project(tmp_path)
    put(home, 'models/accounts.sql', 'select 1 as account_id')
    put(home, 'models/sales_orders.sql', "select '1' as account_id")
    path = 'models/report.sql'
    source = "SELECT * FROM {{ ref('accounts') }} AS a LEFT JOIN "
    head, tail = source + "{{ ref('sa", "') }}\nWHERE a.account_id > 0"
    put(home, path, head + tail)
    app = DataPugApp(workspace(tmp_path))

    async def scenario():
        async with app.run_test(size=(145, 50)) as pilot:
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), path)
            await feedback_ready(app, pilot)
            editor, palette = app.editor, app.palette
            editor.move_cursor((0, len(head)))
            editor.focus()
            await pilot.press('l')
            await pilot.pause(0.05)
            assert palette.suggestions_visible
            palette.highlighted = palette.view.labels.index('sales_orders')
            accept = app.session.completion_keys['completion_accept']
            await pilot.press(accept)
            joined = source + "{{ ref('sales_orders') }} AS so"
            suffix = '\nWHERE a.account_id > 0'
            assert editor.text == joined + suffix
            assert editor.cursor_location == (0, len(joined))
            assert palette.suggestions_visible
            assert palette.view.entries[0].label == 'ON a.account_id = so.account_id::integer'
            await pilot.press(accept)
            assert editor.text == joined + ' ON a.account_id = so.account_id::integer' + suffix
            assert not app.session.history

    asyncio.run(scenario())


def test_authored_projection_inherits_indexed_upstream_type(tmp_path):
    home = project(tmp_path)
    put(home, 'models/sources.yml', '''sources:
  - name: landing
    tables: [{name: orders, columns: [{name: customer_code, data_type: bigint}]}]
''')
    put(home, 'models/recent.sql', "select customer_code as order_key from {{ source('landing', 'orders') }}")
    index = DbtIndex(DbtFiles(home), {}, include_artifact=False)
    schema = SchemaContext((TableDef('customers', columns=(ColumnDef('order_key', 'text'),)),))
    sql = "SELECT * FROM customers c JOIN {{ ref('recent') }} AS r ON r.order_key = c.order_key|"
    result = at(index, sql, schema)
    assert applied(sql, result, result.items[0]) == sql[:-1] + '::bigint'


def test_completed_equality_with_literal_ref_qualifier(index):
    ref = "{{ ref('model') }}"
    sql = f'SELECT * FROM local_input a JOIN {ref} ON a.code = {ref}.model_key|'
    schema = SchemaContext((TableDef('local_input', columns=(ColumnDef('code', 'text'),)),))
    result = at(index, sql, schema)
    assert applied(sql, result, result.items[0]) == sql[:-1] + '::text'
    assert '_d0_' not in repr(result)


@pytest.mark.parametrize('tail', [
    ' /* existing */ on true', ' -- existing\n UsInG (model_key)',
    ' {% if flag %} ON true {% endif %}', ' {% if flag %} WHERE true {% else %} USING (model_key) {% endif %}',
    ' {% if flag %}{% endif %} ON true', ' {% if flag', ' {% if flag %} WHERE true',
    " {{ 'ON ' ~ condition }}", '(renamed_key) ON true',
])
def test_predicate_cannot_conflict_with_an_authored_tail(index, tail):
    sql = "SELECT * FROM local_input a JOIN {{ ref('model') }} AS m|" + tail
    result = at(index, sql, SchemaContext((table('local_input', 'model_key'),)))
    assert result is None or not any(i.label in {'ON', 'USING'} or i.kind == 'join' for i in result.items)


def test_alternative_branch_does_not_supply_a_join_operand(index):
    sql = "{% if first %} SELECT * FROM local_input a {% else %} JOIN {{ ref('model') }} AS m| {% endif %}"
    result = at(index, sql, SchemaContext((table('local_input', 'model_key'),)))
    assert result is None or not result.items


def test_completed_alias_column_list_is_used_in_next_key_edit(index):
    sql = "SELECT * FROM local_input a JOIN {{ ref('model') }} AS m(renamed_key)|"
    result = at(index, sql, SchemaContext((table('local_input', 'renamed_key'),)))
    assert applied(sql, result, result.items[0]) == sql[:-1] + ' ON a.renamed_key = m.renamed_key'


def test_using_after_unaliased_tag_separates_keyword(index):
    sql = "SELECT * FROM local_input a JOIN {{ ref('model') }}|"
    result = at(index, sql, SchemaContext())
    using = next(item for item in result.items if item.label == 'USING')
    assert applied(sql, result, using).startswith(sql[:-1] + ' USING (')


@pytest.mark.parametrize('join', ['JOIN', 'left join', 'LeFt OuTeR JoIn', 'right join', 'full outer join',
                                  'Inner Join', 'cross join', 'natural left join'])
@pytest.mark.parametrize('gap', ['', ' ', '\r\n'])
def test_join_operand_without_any_prior_template(index, join, gap):
    head = 'WITH picked AS (SELECT 1 AS id) SELECT * FROM picked m ' + join
    marked = head + gap + '|'
    result = at(index, marked, SchemaContext((table('public.lookup_table', 'id'),)))
    choices = {(item.kind, item.label): applied(marked, result, item) for item in result.items}
    prefix = head + (gap or ' ')
    assert choices['model', "ref('model')"] == prefix + "{{ ref('model') }} AS m2"
    assert choices['source', "source('logical', 'orders')"] == prefix + "{{ source('logical', 'orders') }} AS o"
    assert choices['cte', 'picked'] == prefix + 'picked AS p'
    assert choices['table', 'public.lookup_table'] == prefix + 'public.lookup_table AS lt'
    assert {item.kind for item in result.items} <= {'model', 'seed', 'snapshot', 'source', 'table', 'cte'}


@pytest.mark.parametrize(('marked', 'expected'), [
    ('mo|del AS "Kept Alias"(id) ON true', '{{ ref(\'model\') }} AS "Kept Alias"(id)| ON true'),
    ('mo| AS', "{{ ref('model') }} AS m|"),
    ('mo| /* preserve */ chosen USING (id)', "{{ ref('model') }} /* preserve */ chosen| USING (id)"),
    ('MO|\r\nWHERE true', "{{ ref('model') }} AS m|\r\nWHERE true"),
    ('| AS unchanged ON true', " {{ ref('model') }} AS unchanged| ON true"),
    ('|\nON true', " {{ ref('model') }} AS m|\nON true"),
])
def test_join_operand_edit_preserves_suffix_and_caret(index, marked, expected):
    head = "SELECT x.model_key FROM {{ ref('model') }} x LEFT JOIN" + (' ' if marked[0] != '|' else '')
    result = at(index, head + marked, SchemaContext())
    item = next(s for s in result.items if s.kind == 'model')
    text = applied(head + marked, result, item)
    caret = result.context.start + len(item.insert) - item.cursor_back
    assert text[:caret] + '|' + text[caret:] == head + expected
    assert 'ref(' not in repr(result.context) and '_j0_' not in repr(result)


@pytest.mark.parametrize('marked', [
    "{% set mode = 'full' %}\nSELECT {{ var('metric') }} FROM {{ ref(var('input')) }} x LEFT JOIN|",
    "SELECT * FROM t {% if flag %} LEFT JOIN u USING (id) {% else %} CROSS JOIN v {% endif %} LEFT JOIN |",
    "SELECT * FROM t {% if flag %} LEFT JOIN | {% else %} WHERE true {% endif %}",
    "SELECT * FROM t LEFT JOIN | {% if flag %} ON true {% else %} USING (id) {% endif %}",
    "{% set captured %}SELECT * FROM nope{% endset %} SELECT * FROM t JOIN|",
    "SELECT * FROM (SELECT * FROM t LEFT JOIN |) AS nested",
])
def test_safe_template_paths_offer_actual_resources(index, marked):
    result = at(index, marked, SchemaContext())
    assert {s.kind for s in result.items} >= {'model', 'source'}


@pytest.mark.parametrize('marked', [
    'SELECT * FROM t WHERE x LEFT JOIN|', 'SELECT * FROM t GROUP BY x JOIN |',
    'SELECT left join| FROM t', 'SELECT * FROM t WHERE f(left join|)',
    'SELECT * FROM t WHERE t.join|', 'SELECT * FROM t ORDER BY join|',
    'SELECT * FROM t INNER OUTER JOIN |', 'SELECT * FROM t LEFT JOIN |accounts',
    "SELECT * FROM t LEFT JOIN | {{ ref('model') }} on true", 'SELECT * FROM t JOIN | (SELECT 1) a',
    'SELECT * FROM t JOIN | /* keep */ abc AS b', 'SELECT * FROM t JOIN |schema.existing AS b',
    "SELECT 'FROM t LEFT JOIN|'", 'SELECT * FROM t -- LEFT JOIN|', 'SELECT * FROM t /* JOIN | */',
    'SELECT $$FROM t LEFT JOIN |$$', '{# SELECT * FROM t JOIN | #}',
    '{% raw %}SELECT * FROM t LEFT JOIN |{% endraw %}',
    '{% set snippet %}SELECT * FROM t LEFT JOIN |{% endset %}',
    '{% macro snippet() %}SELECT * FROM t LEFT JOIN |{% endmacro %}',
    'SELECT * FROM t {% if bad %} WHERE true {% endif %} LEFT JOIN|',
    '{% if flag %} SELECT * FROM t {% else %} JOIN | {% endif %}',
    'SELECT * FROM t JOIN | {% if flag %} ready {% else %} ON true {% endif %}',
    'SELECT * FROM t LEFT JOIN | {{ choose_relation() }}', 'SELECT * FROM t JOIN u AS |',
    'SELECT * FROM t JOIN u ON u.|', 'SELECT * FROM t JOIN u|.name',
])
def test_dbts_do_not_fill_unproven_operand(index, marked):
    result = at(index, marked, SchemaContext())
    assert result is None or not any(s.kind in {'model', 'source'} for s in result.items)


def test_paths_intersect_ctes_and_avoid_aliases_from_either_arm(index):
    sql = ('WITH shared_cte AS (SELECT 1) {% if flag %}, conditional_cte AS (SELECT 1) {% endif %} '
           'SELECT * FROM shared_cte {% if flag %} m {% else %} m2 {% endif %} JOIN|')
    result = at(index, sql, SchemaContext())
    assert [s.label for s in result.items if s.kind == 'cte'] == ['shared_cte']
    assert next(s.insert for s in result.items if s.kind == 'model').endswith(' AS m3')


def test_relation_menu_uses_resolvable_qualified_versioned_calls(tmp_path):
    root = project(tmp_path)
    put(root, 'models/anchor.sql', 'select 1')
    nodes = {f'model.{pkg}.orders.v{v}': node('orders', package_name=pkg, version=v, latest_version=2)
             for pkg in ('one', 'two') for v in (1, 2)}
    nodes['model.demo.anchor'] = node('anchor')
    sources = {f'source.{pkg}.shared.orders': dict(package_name=pkg, source_name='shared', name='orders')
               for pkg in ('one', 'two')}
    manifest(root, nodes, sources)
    index = DbtIndex(DbtFiles(root), {})
    result = at(index, 'SELECT * FROM base JOIN ord|', SchemaContext())
    assert {s.label for s in result.items if s.kind == 'model'} == {
        f"ref('{pkg}', 'orders', version={v})" for pkg in ('one', 'two') for v in (1, 2)}
    assert not any(s.kind == 'source' for s in result.items)


def test_literal_names_round_trip_through_the_index(tmp_path):
    from datapug_dbt.dbt_index import template_calls

    root = project(tmp_path)
    put(root, 'models/sources.yml', '''sources:
  - name: "raw's"
    tables: [{name: 'line-items'}]
''')
    index = DbtIndex(DbtFiles(root), {}, include_artifact=False)
    sql = 'SELECT * FROM base JOIN|'
    result = at(index, sql, SchemaContext())
    item = next(s for s in result.items if s.kind == 'source')
    call, = template_calls(applied(sql, result, item))
    assert not call.dynamic and call.args == ("raw's", 'line-items')
    assert index.resolve(call.kind, call.args, call.kwargs).name == 'line-items'


def test_accepted_join_in_reachable_arm_offers_only_legal_predicates(index):
    sql = "SELECT * FROM t {% if flag %} LEFT JOIN | {% else %} WHERE true {% endif %}"
    result = at(index, sql, SchemaContext())
    model = next(s for s in result.items if s.kind == 'model')
    edited = applied(sql, result, model)
    caret = result.context.start + len(model.insert) - model.cursor_back
    after = complete_dbt_sql(index, edited, caret, SchemaContext(), dialect='postgres', manual=False)
    assert [s.label for s in after.items] == ['ON', 'USING']


def test_branch_and_lexer_limits_do_not_offer_partial_catalogs(index):
    variants = "{% if flag %} /* one */ {% else %} /* two */ {% endif %}\n" * 5
    for sql in (variants + 'SELECT * FROM t LEFT JOIN|', 'SELECT ' + '0 + ' * 13000 + '1 FROM t LEFT JOIN|'):
        result = at(index, sql, SchemaContext())
        assert result is None or not result.items


@pytest.mark.parametrize(('sql', 'ending'), [
    ('SELECT * FROM t {% if flag %} LEFT JOIN|{% endif %}', "LEFT JOIN {{ ref('model') }} AS m{% endif %}"),
    ('SELECT * FROM t JOIN | AS ON true', "JOIN {{ ref('model') }} AS m ON true"),
])
def test_zero_width_transition_at_control_or_unfinished_alias(index, sql, ending):
    result = at(index, sql, SchemaContext())
    item = next(s for s in result.items if s.kind == 'model')
    assert applied(sql, result, item).endswith(ending)


_CONDITIONAL_QUERY = '''WITH picked AS (
  SELECT DISTINCT ON (model_key) model_key, pick_label FROM {{ ref('unindexed') }}
)
SELECT CASE {% if var('extra', false) %} WHEN n.score > {{ var('floor') }} THEN 1 {% endif %}
            ELSE 0 END AS flag
FROM native_rows n
LEFT JOIN picked AS p ON p.model_key = n.model_key
LEFT JOIN {{ ref('model') }} m'''


@pytest.mark.parametrize('manual', [False, True], ids=['typing', 'requested'])
def test_case_block_preserves_join_scope(index, manual):
    schema = SchemaContext((table('native_rows', 'model_key', 'score'), table('decoy', 'never_offer')))

    def offer(tail, suffix=''):
        marked = _CONDITIONAL_QUERY + tail + '|' + suffix
        return complete_dbt_sql(index, marked.replace('|', ''), marked.index('|'), schema, dialect='postgres', manual=manual)

    continuation = offer('')
    assert {'ON', 'ON n.model_key = m.model_key', 'ON p.model_key = m.model_key'} <= {
        i.label for i in continuation.items}
    later = '\nLEFT JOIN decoy AS future ON true'
    aliases = offer(' ON ', later)
    assert {i.label for i in aliases.items if i.kind == 'alias'} == {'n', 'p', 'm'}
    for alias, names in [('n', {'model_key', 'score'}), ('p', {'model_key', 'pick_label'}), ('m', {'model_key'})]:
        cols = offer(f' ON {alias}.', later)
        assert {i.insert for i in cols.items} == names
    result = offer(' ON n.model_key = m.mo', 'del_key' + later)
    item = next(i for i in result.items if i.label == 'm.model_key')
    assert applied(_CONDITIONAL_QUERY + ' ON n.model_key = m.mo|del_key' + later, result, item) == (
        _CONDITIONAL_QUERY + ' ON n.model_key = m.model_key' + later)


def test_conditional_source_only_offers_shared_fields(index):
    sql = "SELECT * FROM anchor a JOIN {% if choice %} {{ ref('model') }} {% else %} local_rows {% endif %} x ON x.|"
    result = at(index, sql, SchemaContext((table('local_rows', 'local_only', 'model_key'),)))
    assert [i.insert for i in result.items] == ['model_key']
    assert not at(index, sql, SchemaContext((table('local_rows', 'local_only'),))).items


def test_unknown_bindings_do_not_override_known_alias_or_borrow_columns(index):
    query = _CONDITIONAL_QUERY + " LEFT JOIN {{ ref('absent') }} AS x ON "
    schema = SchemaContext((table('native_rows', 'model_key'), table('absent', 'trap')))
    for spelling, reason in [('x', 'offline columns'), ('native_rows', 'qualifier'), ('later', 'qualifier')]:
        result = at(index, query + spelling + '.| LEFT JOIN absent later ON true', schema)
        assert not result.items and reason in result.hint.casefold()


def test_without_project_offer_authored_cte_and_cached_native_joins():
    sql = _CONDITIONAL_QUERY + ' ON true LEFT JOIN |'
    result = at(None, sql, SchemaContext((table('local_rows', 'id'),)))
    assert {i.label for i in result.items} == {'picked', 'local_rows'}
    assert 'dbt project' in result.hint


def test_opaque_control_block_explains_why_no_edit_is_safe(index):
    sql = "SELECT * FROM data d {% for r in refs %} JOIN {{ r }} AS m ON m.| {% endfor %}"
    result = at(index, sql, SchemaContext((table('m', 'secret'),)))
    assert not result.items and 'scope' in result.hint and 'template' in result.hint


def test_duplicate_alias_cannot_combine_two_relations_columns(index):
    sql = "SELECT * FROM local_rows x JOIN {{ ref('model') }} AS x ON x.|"
    result = at(index, sql, SchemaContext((table('local_rows', 'private_to_local'),)))
    assert not result.items and 'distinct aliases' in result.hint
