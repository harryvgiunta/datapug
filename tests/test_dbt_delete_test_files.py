"""Deleting a test file must not remove shared YAML, fixtures, or concurrent edits."""
import pytest

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_delete import apply_file_delete, deletable_files, plan_file_delete
from datapug_dbt.dbt_files import DbtFiles
from tests.test_dbt_exchange import project, put


UNIT_YAML = "version: 2\nunit_tests:\n  - name: orders_case\n    model: orders\n    given: []\n    expect: {rows: []}\n"


@pytest.mark.parametrize("path,text", [
    ("checks/assert_orders.sql", "select * from {{ ref('orders') }} where id < 0\n"),
    ("checks/generic/positive.sql", "{% test positive(model) %} select * from {{ model }} {% endtest %}\n"),
    ("transforms/orders_case.yml", UNIT_YAML),
    ("checks/orders_case.yaml", UNIT_YAML + "  - name: another_case\n    model: orders\n"),
])
def test_delete_reviewed_test_file_preserves_neighbors(tmp_path, path, text):
    root = project(tmp_path, model_path="transforms", extra={"test-paths": ["checks"]})
    target = put(root, path, "\ufeff" + text.replace("\n", "\r\n"))
    neighbors = {
        "transforms/orders.sql": "select 1 as id\n",
        "transforms/schema.yml": "models: [{name: orders, tests: [unique]}]\n",
        "checks/keep.sql": "select 2\n",
        "checks/fixtures/rows.sql": "select 3\n",
    }
    before = {p: put(root, p, value).read_bytes() for p, value in neighbors.items()}
    files = DbtFiles(root)
    assert path in deletable_files(files, kind="test")
    plan = plan_file_delete(files, path, kind="test")
    assert target.is_file() and plan.before.bom
    apply_file_delete(files, plan)
    assert not target.exists()
    assert all((root / p).read_bytes() == value for p, value in before.items())
    assert not list(root.rglob(".datapug-*"))


def test_test_picker_and_review_protect_shared_yaml_fixtures_and_foreign_paths(tmp_path):
    root = project(tmp_path, extra={"test-paths": ["checks"], "target-path": "checks/build"})
    put(root, ".dbtignore", "checks/ignored.sql\n")
    put(root, "checks/.gitignore", "private.sql\n")
    put(root, "checks/nested/dbt_project.yml", "name: nested\n")
    eligible = {
        "checks/ok.sql": "select 1\n",
        "models/units.yml": UNIT_YAML,
    }
    excluded = {
        "models/shared.yml": UNIT_YAML + "models: [{name: orders}]\n",
        "models/empty.yml": "unit_tests: []\n",
        "models/bad.yml": "unit_tests: [\n",
        "models/not_a_test.sql": "select 2\n",
        "checks/fixtures/rows.sql": "select 3\n",
        "checks/fixtures/units.yml": UNIT_YAML,
        "checks/nested/other.sql": "select 4\n",
        "checks/ignored.sql": "select 5\n",
        "checks/private.sql": "select 6\n",
        "checks/build/compiled.sql": "select 7\n",
        "tests/old.sql": "select 8\n",
    }
    for path, text in eligible.items() | excluded.items():
        put(root, path, text)
    files = DbtFiles(root)
    assert set(deletable_files(files, kind="test")) == set(eligible)
    for path, text in excluded.items():
        with pytest.raises(DbtError):
            plan_file_delete(files, path, kind="test")
        assert (root / path).read_bytes() == text.encode()


@pytest.mark.parametrize("change", ["dirty", "disk", "config", "late-config", "late-recreate"])
def test_test_delete_revalidates_review_and_preserves_concurrent_files(tmp_path, monkeypatch, change):
    root = project(tmp_path)
    path = "tests/check.sql"
    target = put(root, path, "select 1\n")
    files = DbtFiles(root)
    plan = plan_file_delete(files, path, kind="test")
    expected = b"select 1\n"
    dirty = ()
    if change == "dirty":
        dirty = (path,)
    elif change == "disk":
        expected = b"select 2\n"
        target.write_bytes(expected)
    elif change == "config":
        put(root, "dbt_project.yml", "name: demo\ntest-paths: [elsewhere]\n")
    else:
        publish = DbtFiles._publish

        def capture_then_change(*args, **kwargs):
            captured = publish(*args, **kwargs)
            if change == "late-config":
                put(root, "dbt_project.yml", "name: demo\ntest-paths: [elsewhere]\n")
            else:
                target.write_bytes(b"external save\n")
            return captured

        monkeypatch.setattr(DbtFiles, "_publish", capture_then_change)
        if change == "late-recreate":
            expected = b"external save\n"
    with pytest.raises(DbtError):
        apply_file_delete(files, plan, dirty=dirty)
    assert target.read_bytes() == expected
    if change == "late-recreate":
        retained, = root.rglob("captured")
        assert retained.read_bytes() == b"select 1\n"


def test_unit_yaml_picker_is_bounded_but_known_path_remains_deletable(tmp_path, monkeypatch):
    root = project(tmp_path)
    target = put(root, "models/unit.yml", UNIT_YAML)
    monkeypatch.setattr("datapug_dbt.dbt_delete._TEST_YAML_CHAR_LIMIT", 1)
    files = DbtFiles(root)
    with pytest.raises(DbtError, match="size limit"):
        deletable_files(files, kind="test")
    apply_file_delete(files, plan_file_delete(files, "models/unit.yml", kind="test"))
    assert not target.exists()
