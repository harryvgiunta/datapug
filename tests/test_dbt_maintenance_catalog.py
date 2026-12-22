import pytest

from datapug.engine.datasources import EngineError
from datapug_dbt.tui.dbt_maintenance_catalog import current_doc_schema


def test_private_catalog_excludes_temporary_tables_and_preserves_editor_snapshot(parquet_source):
    source = parquet_source
    original = source.datasets
    source.con.execute('CREATE TEMP TABLE scratch(i INTEGER)')
    source.con.execute('CREATE TABLE durable(i INTEGER)')
    snapshot = current_doc_schema(source, source.con)
    assert {t.name for t in snapshot.tables} == {'data', '"main"."durable"'}
    assert source.datasets is original and '"main"."durable"' not in original
    with pytest.raises(EngineError, match='connection or transaction changed'):
        current_doc_schema(source, object())
    source.con.execute('BEGIN')
    source._transaction = True
    try:
        with pytest.raises(EngineError, match='connection or transaction changed'):
            current_doc_schema(source, source.con)
    finally:
        source.con.execute('ROLLBACK')
        source._transaction = False
