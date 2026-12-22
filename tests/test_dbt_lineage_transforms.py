"""Transformations annotate value edges without changing rename authority."""
import pytest

from datapug_dbt.dbt_analysis import analyze_file, documentation_projection
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug.sql import SchemaContext
from tests.test_dbt_exchange import project, put


@pytest.mark.parametrize(('projection', 'kind'), [
    ('amount', 'passthrough'), ('amount AS refund', 'renamed'),
    ('amount AS amount', 'passthrough'), ('amount * 2 AS refund', 'derived/expression'),
    ('sum(amount) AS refund', 'aggregated'),
    ('sum(amount) OVER () AS refund', 'aggregated'),
])
def test_projection_transformation_keeps_immediate_origin(tmp_path, projection, kind):
    root = project(tmp_path)
    put(root, 'models/stg_orders.sql', 'select 1 as amount')
    sql = f"select {projection} from {{{{ ref('stg_orders') }}}}"
    put(root, 'models/fct_orders.sql', sql)
    index = DbtIndex(DbtFiles(root), {})
    node = index.for_path('models/fct_orders.sql')[0]
    result = analyze_file(index, node.path, sql, 'postgres', SchemaContext())
    documented, _ = documentation_projection(index, node, 'postgres', SchemaContext())
    for column in (result.columns[0], documented[0]):
        assert column.transformation == kind
        assert [(o.key, o.column) for o in column.origins] == [
            (index.for_path('models/stg_orders.sql')[0].key, 'amount')]


def test_cte_transform_survives_alias_and_resets_at_model_boundary(tmp_path):
    root = project(tmp_path)
    put(root, 'models/base.sql', 'select 1 as amount')
    sql = "with totals as (select sum(amount) as total from {{ ref('base') }}) select total as renamed from totals"
    put(root, 'models/totals.sql', sql)
    downstream = "select renamed from {{ ref('totals') }}"
    put(root, 'models/report.sql', downstream)
    index = DbtIndex(DbtFiles(root), {})
    assert analyze_file(index, 'models/totals.sql', sql, 'postgres', SchemaContext()).columns[0].transformation == 'aggregated'
    output = analyze_file(index, 'models/report.sql', downstream, 'postgres', SchemaContext()).columns[0]
    assert output.transformation == 'passthrough'
    assert output.origins[0].key == index.for_path('models/totals.sql')[0].key
