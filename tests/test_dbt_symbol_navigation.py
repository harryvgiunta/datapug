"""Literal-only dbt navigation against generated local drafts and artifact metadata."""
from __future__ import annotations

import asyncio
import json

import pytest

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_analysis import DbtAnalysis
from datapug_dbt.dbt_compiled_mapping import counterpart
from datapug_dbt.dbt_files import DbtFiles, file_revision
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_references import find_references, local_symbol_at
from datapug.sql import SchemaContext
from datapug_dbt.tui.dbt_model_completion import complete_dbt, complete_description
from tests.test_dbt_exchange import node, project, put


def test_consumers_follow_yaml_drafts_not_local_manifest_edges(tmp_path):
    home = project(tmp_path)
    for model in ['orders', 'payments']:
        put(home, f'models/{model}.sql', 'select 1 as id')
    for subdir in ('generic', 'fixtures'):
        put(home, f'tests/{subdir}/not_a_singular_test.sql', "select * from {{ ref('orders') }}")
    path = 'models/consumers.yml'
    draft = '''version: 2
models:
  - name: payments
    columns:
      - name: id
        data_tests:
          - unique
          - relationships:
              arguments: {to: "ref('orders')", field: id}
semantic_models:
  - name: payment_facts
    model: ref('payments')
    measures: [{name: amount, agg: sum}]
metrics:
  - name: gross
    type: simple
    type_params: {measure: amount}
exposures:
  - name: dashboard
    depends_on: ["ref('payments')", "metric('gross')"]
  - name: opaque
    depends_on: ["ref(var('which'))"]
unit_tests:
  - name: golden
    model: payments
    given: [{input: "ref('orders')"}]
'''
    put(home, path, draft.replace("ref('payments')", "ref('orders')"))
    artifacts = {'metadata': {'project_name': 'demo'}, 'nodes': {'model.demo.orders': node('orders')},
                 'exposures': {}, 'metrics': {}}
    for kind, name, package in [('exposure', 'dashboard', 'demo'), ('metric', 'gross', 'demo'),
                                ('exposure', 'board', 'external'), ('metric', 'kpi', 'external')]:
        uid = f'{kind}.{package}.{name}'
        artifacts[kind + 's'][uid] = dict(name=name, package_name=package, resource_type=kind,
                                          depends_on={'nodes': ['model.demo.orders']})
    put(home, 'target/manifest.json', json.dumps(artifacts))
    index = DbtIndex(DbtFiles(home), {path: draft})
    def downstream(name, transitive=False):
        key = index.resolve('ref', [name], {}).key
        return {(r.kind, r.name) for r in index.dependencies(key, direction='downstream', transitive=transitive)}
    assert downstream('orders') == {('exposure', 'board'), ('metric', 'kpi'),
                                    ('test', 'relationships on demo.payments.id'), ('unit_test', 'golden')}
    assert downstream('payments') == {('semantic_model', 'payment_facts'), ('exposure', 'dashboard'),
                                      ('test', 'unique on demo.payments.id'),
                                      ('test', 'relationships on demo.payments.id'), ('unit_test', 'golden')}
    assert ('metric', 'gross') in downstream('payments', transitive=True)
    assert any('nonliteral' in warning for warning in index.warnings)
    deleted = DbtIndex(DbtFiles(home), {path: 'version: 2\n'})
    assert not any(r.name in {'dashboard', 'gross'} for r in deleted.resources.values())


def test_local_definition_references_and_completion_use_current_drafts(tmp_path):
    home = project(tmp_path, extra={'docs-paths': ['handbook']})
    model, macro, doc, props = 'models/orders.sql', 'macros/math.sql', 'handbook/terms.md', 'models/schema.yml'
    sql = "select {{ demo.total(1) }} + {{ total(2) }} as n\n{# {{total(3)}} #}"
    code = '{% macro total(n) %}{{ n }}{% endmacro %}'
    markdown = 'Terms\n{% docs turnover %}A sum.{% enddocs %}'
    yaml = '''version: 2
models:
  - name: orders
    description: "Read {{ doc('demo', 'turnover') }}"
    meta: {example: "{{ doc('turnover') }}"}
    # {{ doc('turnover') }}
'''
    put(home, model, sql)
    put(home, macro, '{% macro old() %}1{% endmacro %}')
    put(home, doc, '{% docs retired %}old{% enddocs %}')
    put(home, 'models/outside.md', '{% docs excluded %}not configured{% enddocs %}')
    index = DbtIndex(DbtFiles(home), {macro: code, doc: markdown, props: yaml})
    def uses(path, text, at):
        return find_references(index, path, text, at, DbtAnalysis(), SchemaContext())
    macro_def = local_symbol_at(index, model, sql, sql.index('total'))
    assert (macro_def.path, macro_def.row) == (macro, 0)
    macro_refs = uses(macro, code, code.index('total'))
    assert macro_refs.limited
    assert [(l.path, l.row, l.column) for l in macro_refs.locations] == [
        (model, 0, sql.index('demo.total')), (model, 0, sql.index('total(2)'))]
    assert uses(model, sql, sql.index('total(1)')).label == macro_refs.label
    doc_def = local_symbol_at(index, props, yaml, yaml.index('turnover'))
    assert (doc_def.path, doc_def.row, doc_def.name) == (doc, 1, 'turnover')
    refs = uses(doc, markdown, markdown.index('turnover'))
    hit, = refs.locations
    assert (hit.path, hit.row, hit.revision) == (props, 3, file_revision(yaml))
    assert hit.column == yaml.splitlines()[3].index('doc(')
    inside = yaml.index('turnover') + 3
    result = complete_description(index, props, yaml, inside)
    assert [item.label for item in result.items] == ['turnover']
    assert yaml[result.context.start:result.context.end] == "'turnover'"
    assert complete_description(index, props, yaml, yaml.rindex('turnover') + 3) is None
    assert complete_description(index, props, yaml + ' ', inside) is None
    for expr, prefix in [("{{ doc('tu') }}", 'tu'), ('{{ demo.to }}', 'demo.to')]:
        choices = complete_dbt(index, expr, expr.index(prefix) + len(prefix), True)
        assert [item.label for item in choices.items] == (['turnover'] if prefix == 'tu' else ['demo.total'])


def test_schema_and_unit_test_version_filters(tmp_path):
    home = project(tmp_path)
    for version in ('1', '2'):
        put(home, f'models/orders_v{version}.sql', 'select 1 as id')
    props = '''models:
  - name: orders
    latest_version: 2
    columns: [{name: id, data_tests: [unique]}]
    versions:
      - v: 1
      - v: 2
        columns: [{exclude: [id]}]
unit_tests:
  - {name: both, model: orders}
  - {name: current, model: orders, versions: {exclude: [1]}}
'''
    index = DbtIndex(DbtFiles(home), {'models/schema.yml': props})
    def consumers(version):
        model = index.resolve('ref', ['orders'], {'v': version})
        return {item.name for item in index.dependencies(model.key, direction='downstream')}
    assert consumers(1) == {'unique on demo.orders.id (v1)', 'both'}
    assert consumers(2) == {'both', 'current'}


def test_ambiguous_declarations_and_yaml_comments_are_not_references(tmp_path):
    home = project(tmp_path)
    md = '{% docs one %}A{% enddocs %}{% docs one %}B{% enddocs %}'
    put(home, 'models/duplicates.md', md)
    put(home, 'models/orders.sql', 'select 1')
    props = 'models/conf.yml'
    text = '''models:
  - name: orders
    description: | # {{ doc('one') }}
      Literal body.
    config: {meta: {description: "{{ doc('one') }}"}}
'''
    index = DbtIndex(DbtFiles(home), {props: text})
    assert index.symbols['doc', 'one'] is None
    assert index.description_ranges[props] == ()
    assert not complete_dbt(index, "{{ doc('o') }}", 9, True).items


@pytest.mark.parametrize('sql,word', [
    ('select {{ missing() }}', 'missing'), ("select {{ adapter.dispatch('total')() }}", 'dispatch'),
    ('select {{ doc(which) }}', 'which'), ('{% set total = other %}select {{ total() }}', 'total()'),
    ('select {{ obj.demo.total() }}', 'total'), ("select {{ missing(ref('orders')) }}", 'missing'),
    ('{% macro total() %}2{% endmacro %}select {{ total() }}', 'total() }}'),
])
def test_unsupported_jinja_never_reports_enclosing_model(tmp_path, sql, word):
    home = project(tmp_path)
    path = 'models/orders.sql'
    put(home, path, sql)
    put(home, 'macros/math.sql', '{% macro total() %}1{% endmacro %}')
    index = DbtIndex(DbtFiles(home), {})
    with pytest.raises(DbtError):
        find_references(index, path, sql, sql.index(word), DbtAnalysis(), SchemaContext())


def test_compiled_counterpart_is_bidirectional_only_for_provable_positions():
    source = "select x\nfrom {{ ref('orders') }}\nwhere x > 10"
    compiled = 'select x\nfrom "analytics"."orders"\nwhere x > 10'
    for word in ['select', 'from', 'where', '10']:
        assert counterpart(source, compiled, source.index(word)) == compiled.index(word)
        assert counterpart(source, compiled, compiled.index(word), from_compiled=True) == source.index(word)
    assert counterpart(source, compiled, source.index('ref')) is None
    assert counterpart(source, compiled, compiled.index('analytics'), from_compiled=True) is None
    assert counterpart(source, 'unexpected ' + compiled, 0) is None
    source = "{{ ref('a') }} from {{ ref('b') }}"
    assert counterpart(source, 'a from b from c', source.index(' from ')) is None
    assert counterpart('{% if x %}select 1{% endif %}', 'select 1', 12) is None
    assert counterpart("select {{ ref('a') }} as a", 'select a union select b as a', 1) is None
    assert counterpart("select 1 {{- ref('a') }}", 'select 1a', 2) is None
    assert counterpart('select 1', 'select 1', 4) == 4


def test_definition_navigation_to_draft_doc(tmp_path, d1_source):
    from datapug.tui.app import DataPugApp
    from datapug.tui.session import Session
    from tests.test_dbt_analysis import feedback_ready
    from tests.test_dbt_workspace import open_home

    home = project(tmp_path)
    put(home, 'models/orders.sql', 'select 1')
    doc = 'models/terms.md'
    put(home, doc, 'Terms\n{% docs old %}old{% enddocs %}')
    yaml = "models:\n  - name: orders\n    description: \"{{ doc('new_term') }}\"\n"
    put(home, 'models/schema.yml', yaml)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'data'))

    async def scenario():
        async with app.run_test(size=(120, 44)) as pilot:
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), doc)
            app.editor.load_text('Terms\n\n{% docs new_term %}updated{% enddocs %}')
            app.open_dbt_file(str(home), 'models/schema.yml')
            await feedback_ready(app, pilot)
            app.action_dbt_definition(yaml.index('new_term'))
            assert app._dbt_file['path'] == doc and app.editor.cursor_location == (2, len('{% docs '))
    asyncio.run(scenario())
