import pytest

from datapug.dbt_files import DbtFiles
from datapug.dbt_index import DbtIndex
from datapug.dbt_model_overlay import model_overlay
from datapug.engine import DataSource
from datapug.sql import ColumnDef
from datapug.tui import session as session_module
from datapug.tui.session import HistoryEntry, Session
from tests.test_dbt_exchange import project, put


def test_model_overlay_matches_full_graph_without_disk_reads(tmp_path, monkeypatch):
    root = project(tmp_path)
    path = 'models/revenue.sql'
    for name in ('orders', 'items'):
        put(root, f'models/{name}.sql', 'select 1 as id')
    sql = "select * from {{ ref('orders') }}"
    put(root, path, sql)
    put(root, 'models/consumer.sql', "select * from {{ ref('revenue') }}")
    project_files = DbtFiles(root)
    base = DbtIndex(project_files, {})
    drafts = {path: "select * from {{ ref('items') }} join {{ ref('missing') }} using (id)"}
    expected = DbtIndex(project_files, drafts)
    monkeypatch.setattr(project_files, 'read', lambda *args: pytest.fail('model edit reread disk'))
    monkeypatch.setattr(project_files, 'paths', lambda **kwargs: pytest.fail('model edit rediscovered project'))
    updated = model_overlay(base, {}, drafts)
    assert updated.read(path) == drafts[path] and base.read(path) == sql
    assert updated.upstream == expected.upstream
    assert updated.downstream == expected.downstream
    assert updated.unresolved == expected.unresolved
    assert updated.resources is base.resources
    assert updated._indexed_calls == expected._indexed_calls
    assert updated._indexed_text_chars == expected._indexed_text_chars
    assert model_overlay(updated, drafts, drafts) is updated
    assert model_overlay(updated, drafts, {}) is None
    for changed in ({'dbt_project.yml': 'name: changed'}, {'models/new.sql': 'select 1'}, {path: '{{ ref('}):
        assert model_overlay(base, {}, changed) is None


def test_changed_config_reindexes_metadata_but_body_edits_stay_incremental(tmp_path):
    root = project(tmp_path)
    path = 'models/subject.sql'
    config = "{{ config(meta={'layer': 'staging'}) }}\n"
    put(root, path, config + 'select 1 as id')
    index = DbtIndex(DbtFiles(root), {})
    assert model_overlay(index, {}, {path: config + 'select 2 as id'}) is not None
    changed = config.replace('staging', 'mart') + 'select 1 as id'
    assert model_overlay(index, {}, {path: changed}) is None
    refreshed = DbtIndex(DbtFiles(root), {path: changed})
    assert refreshed.for_path(path)[0].layer == 'mart'


def test_history_ranking_only_parses_new_rows_and_rebinds_new_snapshot(tmp_path, monkeypatch):
    source = DataSource('offline', 'Offline', '', 'disconnected', 'postgres', default_schema='sales',
                        datasets={'sales.orders': {'rows': None, 'columns': (ColumnDef('id', 'integer'),)}})
    session = Session({source.id: source}, data_dir=tmp_path)

    def entry(doc):
        return HistoryEntry('', source.id, 'postgres', 0, 0, doc, session.source_key())

    history = session.history
    history.extend([entry('select max(id) from sales.orders'), entry('select min(id) from sales.orders')])
    original = session.completion_usage()
    scan = session_module.lex_sql
    seen = []

    def counted(doc, **kwargs):
        seen.append(doc)
        return scan(doc, **kwargs)

    monkeypatch.setattr(session_module, 'lex_sql', counted)
    history.insert(0, entry('select avg(id) from sales.orders'))
    update = session.completion_usage()
    assert seen == [history[0].doc]
    assert [update['function', '', name] for name in ('avg', 'max', 'min')] == [0, 1, 2]
    assert original['function', '', 'max'] == 0
    assert session.completion_usage() is update and len(seen) == 1
    session.refresh_schema()
    assert session.completion_usage() is update and len(seen) == 1
    source.datasets['sales.orders']['columns'] = (ColumnDef('amount', 'numeric'),)
    session.refresh_schema()
    assert ('column', 'sales.orders', 'id') not in session.completion_usage()
    assert seen[1:] == [row.doc for row in history]
    history.clear()
    assert not session.completion_usage()
