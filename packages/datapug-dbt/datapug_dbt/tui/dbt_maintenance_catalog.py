"""Read a private catalog snapshot for an explicit Document Project review."""
from dataclasses import replace

from datapug.engine.datasources import DataSource, EngineError, refresh_source_schema, transaction_open
from datapug.sql import SchemaContext
from datapug.tui.session import tables_of


def current_doc_schema(source: DataSource, connection: object) -> SchemaContext:
    """Worker only. Never publish review metadata into the editor or its disk cache."""
    with source._lock:
        if connection is None or source.con is not connection or transaction_open(source):
            raise EngineError("The connection or transaction changed. Reopen Document Project.")
        # Discovery replaces the catalog fields on its receiver. Share the locked
        # connection, not the receiver on which editor snapshots depend.
        review = replace(source, datasets={})
        refresh_source_schema(review, namespace=source.catalog_namespace)
    return SchemaContext(tables=tuple(t for t in tables_of(review) if not review.datasets[t.name].get('temp')),
                         default_schema=review.default_schema or review.postgres.get('schema'),
                         pg_visibility=review.pg_visibility if review.dialect == 'postgres' else None,
                         dialect=review.dialect)
