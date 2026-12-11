"""Executed previews provide completion samples, never column inspection results."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from datapug.ai.tasks import TaskEnvelope, build_system_prompt
from datapug.completion.engine import complete
from datapug.sql import relation_name
from datapug.tui import session as session_module
from datapug.tui.session import Session
from tests.test_native_engine import postgres_source


@pytest.fixture(params=["parquet_source", "d1_source", pytest.param("postgres_source", marks=pytest.mark.postgres)])
def result_table(request):
    source = request.getfixturevalue(request.param)
    session = Session({source.id: source})
    if source.dialect == "postgres":
        assert session.run("CREATE TEMP TABLE observed(id int, label text)", record=False).ok
        assert session.run("INSERT INTO observed VALUES (1,'alpha'),(2,'beta'),(3,NULL)", record=False).ok
        return session, source, session.schema.table_by_name("observed").name
    return session, source, next(iter(source.datasets))

def test_executed_alias_seeds_a_later_cte_predicate(result_table, monkeypatch):
    session, source, dataset = result_table
    outcome = session.run(f"SELECT label AS s FROM {dataset} WHERE id = 2", record=False)
    assert outcome.ok and outcome.rows == [["beta"]]
    assert session.run(f"SELECT label FROM {dataset} WHERE id = 1", record=False).ok

    def forbidden(*args, **kwargs):
        pytest.fail("A cached completion must not inspect the column")

    monkeypatch.setattr(session_module, "column_values", forbidden)
    draft = f"WITH q(s) AS (SELECT label FROM {dataset}) SELECT * FROM q x WHERE x.s = 'b"
    offers = complete(draft, len(draft), session.schema, dialect=source.dialect,
                      values=lambda table, column: session.cached_values(source, table, column))
    assert [item.insert for item in offers.items if item.kind == "value"] == ["'beta'"]
    assert session.cached_values(source, dataset, "s") is None
    assert session.cached_values(replace(source, connection_key="other"), dataset, "label") is None
    assert session.cached_values(source, dataset, "label") == (["alpha", "beta"], False)


@pytest.mark.parametrize("projection", ["upper(label) AS label", "CAST(id AS boolean) AS id"])
def test_transformed_projection_does_not_seed_base_column(result_table, projection):
    session, source, dataset = result_table
    assert session.run(f"SELECT {projection} FROM {dataset}", record=False).ok
    assert session.cached_values(source, dataset, "label") is None
    assert session.cached_values(source, dataset, "id") is None


def test_mixed_origin_cte_does_not_seed_first_branch(result_table):
    session, source, dataset = result_table
    sql = (f"WITH q AS (SELECT label FROM {dataset} UNION ALL SELECT 'not-in-table') "
           "SELECT label FROM q")
    assert session.run(sql, record=False).ok
    assert session.cached_values(source, dataset, "label") is None


def test_unknown_scalar_slot_does_not_shift_neighbors(result_table):
    session, source, dataset = result_table
    outcome = session.run(f"SELECT count(*), id FROM {dataset} GROUP BY id ORDER BY id", record=False)
    assert outcome.ok and outcome.rows == [[1, 1], [1, 2], [1, 3]]
    assert session.cached_values(source, dataset, "id") == ([1, 2, 3], False)
    assert session.cached_value_columns == 1


def test_using_star_does_not_attribute_a_same_width_mismatch(result_table):
    session, source, dataset = result_table
    sql = f"SELECT *, 7 FROM {dataset} a JOIN {dataset} b USING (id) ORDER BY id"
    outcome = session.run(sql, record=False)
    assert outcome.ok and outcome.rows[0] == [1, "alpha", "alpha", 7]
    observed = session.cached_values(source, dataset, "label")
    assert observed is None or observed == (["alpha", "beta", None], False)


def test_samples_are_first_seen_typed_and_bounded(result_table):
    session, source, dataset = result_table
    session.update_settings(default_rows=2, value_cache_limit=2)
    outcome = session.run(f"SELECT *, label AS again FROM {dataset} ORDER BY id DESC", record=False)
    assert outcome.ok and outcome.capped
    assert session.cached_values(source, dataset, "id") == ([3, 2], True)
    assert session.cached_values(source, dataset, "label") == ([None, "beta"], True)

    assert session.run(f"SELECT label FROM {dataset} WHERE id = 1", record=False).ok
    assert session.cached_values(source, dataset, "label") == (["alpha", None], True)
    assert session.cached_values(source, dataset, "id") == ([3, 2], True)
    assert not session.run(f"SELECT absent FROM {dataset}", record=False).ok
    assert session.cached_values(source, dataset, "label") == (["alpha", None], True)
    assert session.run(f"SELECT label AS a, label AS b FROM {dataset} WHERE id = 3", record=False).ok
    assert session.cached_values(source, dataset, "label") == ([None, "alpha"], True)

    session.update_settings(default_rows=10, value_cache_limit=1)
    assert session.cached_value_columns == 0
    outcome = session.run(f"SELECT label FROM {dataset} WHERE id < 3 ORDER BY id DESC", record=False)
    assert outcome.ok and not outcome.capped
    assert session.cached_values(source, dataset, "label") == (["beta"], True)


def test_filtered_sample_does_not_replace_explicit_inspection(result_table):
    session, source, dataset = result_table
    assert session.run(f"SELECT label FROM {dataset} WHERE id = 2", record=False).ok
    assert session.cached_values(source, dataset, "label") == (["beta"], False)
    values, capped = session.distinct_values(source, dataset, "label")
    assert set(values) == {"alpha", "beta", None} and not capped
    assert session.run(f"SELECT label FROM {dataset} WHERE id = 1", record=False).ok
    assert session.cached_values(source, dataset, "label")[0][0] == "alpha"
    assert set(session.cached_values(source, dataset, "label")[0]) == set(values)
    assert session.cached_distinct_values(source, dataset, "label") == (values, capped)


def test_samples_do_not_cross_live_connections_or_edited_workspace_targets(parquet_source):
    source = parquet_source
    source.workspace_key = "saved-workspace"
    session = Session({source.id: source})
    assert session.run("SELECT label FROM data WHERE id = 2", record=False).ok
    assert session.cached_values(replace(source, con=None), "data", "label") == (["beta"], False)
    assert session.cached_values(replace(source, con=None, connection_key="other"), "data", "label") is None
    assert session.cached_values(replace(source), "data", "label") is None


def test_sample_scan_budget_and_disabled_cache(parquet_source, monkeypatch):
    source = parquet_source
    session = Session({source.id: source})
    monkeypatch.setattr(session_module, "_SAMPLE_SCAN_CELLS", 2)
    outcome = session.run("SELECT id, label FROM data ORDER BY id", record=False)
    assert outcome.ok and not outcome.capped
    assert session.cached_values(source, "data", "id") == ([1], True)
    assert session.cached_values(source, "data", "label") == (["alpha"], True)
    session.update_settings(value_cache_enabled=False)
    assert session.run("SELECT * FROM data", record=False).ok
    session.update_settings(value_cache_enabled=True)
    assert session.cached_value_columns == 0


def test_column_budget_evicts_least_recent_observation(parquet_source, monkeypatch):
    source = parquet_source
    session = Session({source.id: source})
    monkeypatch.setattr(session_module, "_SAMPLE_COLUMNS", 2)
    assert session.run("CREATE TABLE extra AS SELECT 3 AS id", record=False).ok
    extra = session.schema.table_by_name("extra").name
    assert session.run("SELECT id, label FROM data WHERE id = 1", record=False).ok
    assert session.run("SELECT id FROM data WHERE id = 2", record=False).ok
    assert session.run(f"SELECT id FROM {extra}", record=False).ok
    assert session.cached_values(source, extra, "id") == ([3], False)
    assert session.cached_values(source, "data", "id") == ([2, 1], False)
    assert session.cached_values(source, "data", "label") is None


def test_sample_dedup_does_not_collapse_equal_values_of_different_types():
    values = [True, 1, 1.0, [1], [True], True, 1.0, (True,)]
    retained, capped = session_module._sample_values(values, 10, 4096, False).result
    assert not capped
    assert [type(value) for value in retained] == [bool, int, float, tuple, tuple]
    assert [type(value[0]) for value in retained[3:]] == [int, bool]


def test_held_samples_remain_out_of_saved_state_and_ai_prompt(parquet_source, tmp_path):
    source = parquet_source
    home = tmp_path / "workspace"
    session = Session({source.id: source}, data_dir=home)
    session.update_settings(ai_allow_sample_data=False)
    assert session.run("SELECT label FROM data WHERE id = 1").ok
    assert session.run("SELECT label FROM data WHERE id = 2").ok
    assert session.cached_values(source, "data", "label") == (["beta", "alpha"], False)
    prompt = build_system_prompt(TaskEnvelope(
        action_id="chat", skill="sql-authoring", source_key=session.source_key(source.id),
        dialect=source.dialect, server_version=source.server_version, connected=True,
    ))
    assert '"alpha"' not in prompt and '"beta"' not in prompt
    saved = list(home.glob("*.json"))
    assert saved
    for path in saved:
        text = path.read_text(encoding="utf-8")
        assert '"alpha"' not in text and '"beta"' not in text
    restored = Session({source.id: source}, data_dir=home)
    assert restored.cached_values(source, "data", "label") is None


def test_native_array_observations_supply_bounded_element_completion(parquet_source, monkeypatch):
    session = Session({parquet_source.id: parquet_source})
    assert session.run("CREATE TABLE tags_data AS SELECT ['red', 'blue'] AS tags UNION ALL "
                       "SELECT [repeat('x', 5000)] UNION ALL SELECT ['green']", record=False).ok
    table = session.schema.table_by_name("tags_data")
    assert session.run(f"SELECT tags FROM {table.name}", record=False).ok
    cache = session.cached_values(parquet_source, table.name, "tags")
    assert cache == ([("red", "blue"), ("green",)], True)
    assert session.cached_distinct_values(parquet_source, table.name, "tags") is None

    def forbidden(*args, **kwargs):
        raise AssertionError("Array completion must consume cached observations only")

    monkeypatch.setattr(session_module, "column_values", forbidden)
    prefix = f"SELECT * FROM {table.name} WHERE tags = "
    values = lambda name, column: session.cached_values(parquet_source, name, column)
    result = complete(prefix, len(prefix), session.schema, dialect="duckdb", values=values)
    assert result.items[0].insert == "[]"
    result = complete(prefix + "[]", len(prefix) + 1, session.schema, dialect="duckdb", values=values)
    assert {item.insert for item in result.items if item.kind == "value"} == {"'red'", "'blue'", "'green'"}


def test_clear_revokes_result_from_in_flight_run(parquet_source, monkeypatch):
    source = parquet_source
    session = Session({source.id: source})
    finished, publish = Event(), Event()
    execute = session_module.execute_sql

    def hold_result(*args, **kwargs):
        result = execute(*args, **kwargs)
        finished.set()
        assert publish.wait(5)
        return result

    monkeypatch.setattr(session_module, "execute_sql", hold_result)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.run, "SELECT label FROM data", record=False)
        try:
            assert finished.wait(5)
            session.clear_value_cache()
        finally:
            publish.set()
        assert future.result(timeout=5).ok
    assert session.cached_values(source, "data", "label") is None


def test_autocommit_returning_observes_inserts_but_not_deletes(result_table):
    session, source, dataset = result_table
    if source.dialect == "duckdb":
        assert session.run("CREATE TABLE observed(id int, label text)", record=False).ok
        dataset = relation_name("main", "observed")
    outcome = session.run(f"INSERT INTO {dataset} VALUES (4, 'new') RETURNING label AS s", record=False)
    assert outcome.ok and outcome.rows == [["new"]]
    assert session.cached_values(source, dataset, "label") == (["new"], False)
    outcome = session.run(f"DELETE FROM {dataset} WHERE id = 4 RETURNING label", record=False)
    assert outcome.ok and outcome.rows == [["new"]]
    assert session.cached_values(source, dataset, "label") is None


def test_result_samples_do_not_escape_rollback(postgres_source):
    source = postgres_source
    session = Session({source.id: source})
    assert session.run("CREATE TEMP TABLE observed(label text)", record=False).ok
    dataset = session.schema.table_by_name("observed").name
    assert session.run("BEGIN", record=False).ok
    try:
        inserted = session.run(f"INSERT INTO {dataset} VALUES ('private') RETURNING label", record=False)
        assert inserted.ok and inserted.rows == [["private"]]
        assert session.cached_values(source, dataset, "label") is None
        selected = session.run(f"SELECT label FROM {dataset}", record=False)
        assert selected.ok and selected.rows == [["private"]]
        assert session.cached_values(source, dataset, "label") is None
    finally:
        assert session.run("ROLLBACK", record=False).ok
    assert session.cached_values(source, dataset, "label") is None
