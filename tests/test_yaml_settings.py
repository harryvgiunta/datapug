"""Settings projection and edit targets, without a Textual app or a dbt project."""
from __future__ import annotations

import pytest

from datapug_dbt.tui.yaml_settings import settings_rows
from datapug_dbt.yaml_form import YamlFormDocument


def _sheet(doc, filename="schema.yml"):
    """Mirror selection by either path; a collision would silently steal a cell."""
    def scalars(path):
        if doc.kind(path) in {"mapping", "list"}:
            for child in doc.children(path):
                yield from scalars(child)
        else:
            yield path

    positions = set()
    editable = set()
    rows = {}
    for path, field, cells in settings_rows(doc, filename):
        assert positions.isdisjoint({path, field})
        positions.update((path, field))
        section, setting, value = cells
        assert section and setting
        if doc.kind(field) in {"mapping", "list"}:
            assert path == field and not value
        else:
            if path != field:
                assert field[:-1] == path and field[-1] in {"name", "v"}
            editable.add(field)
        rows[path] = field, cells
    assert editable == set(scalars(()))
    return rows


def test_project_is_only_human_settings_and_one_cell_per_folder():
    text = """name: 'yoolo'
version: '1.0.0'
config-version: 2
profile: 'yoolo'
model-paths: ["models"]
analysis-paths: ["analyses"]
test-paths: ["tests"]
seed-paths: ["seeds"]
macro-paths: ["macros"]
snapshot-paths: ["snapshots"]
clean-targets:
  - "target"
  - "dbt_packages"  # generated
models:
  project:
    marts:
      +materialized: table
"""
    doc = YamlFormDocument(text)
    rows = _sheet(doc, r"C:\work\DBT_PROJECT.YAML")
    assert [cells for _, cells in rows.values()] == [
        ("Project", "Name", "yoolo"), ("Project", "Version", "1.0.0"),
        ("Project", "Config version", "2"), ("Project", "Profile", "yoolo"),
        ("Folders", "Models", "models"), ("Folders", "Analyses", "analyses"),
        ("Folders", "Tests", "tests"), ("Folders", "Seeds", "seeds"),
        ("Folders", "Macros", "macros"), ("Folders", "Snapshots", "snapshots"),
        ("Clean", "Folder", "target"), ("Clean", "Folder", "dbt_packages"),
        ("Models / project / marts", "Materialization", "table"),
    ]
    second, _ = rows["clean-targets", 1]
    assert doc.change("edit", second, value="cache") == text.replace('"dbt_packages"', "cache")
    field, _ = rows["models", "project", "marts", "+materialized"]
    assert doc.change("edit", field, value="view") == text.replace(": table", ": view")
    assert doc.text == text


def test_project_config_prefixes_are_labels_only_and_empty_settings_remain_addable():
    doc = YamlFormDocument("""model-paths: []
models:
  my_Package:
    +enabled: false
    +tags: ["+literal", "-nightly"]
    +persist_docs: {columns: true}
    staging_area: {}
vars:
  -custom_flag: -2
""")
    rows = _sheet(doc, "nested/dbt_project.yml")
    assert rows["model-paths",][1] == ("Folders", "Add models folder", "")
    prefix = ("models", "my_Package")
    assert rows[*prefix, "+enabled"][1] == ("Models / my_Package", "Enabled", "false")
    assert rows[*prefix, "+tags", 0][1] == ("Models / my_Package", "Tags", "+literal")
    assert rows[*prefix, "+tags", 1][1][-1] == "-nightly"
    assert rows[*prefix, "+persist_docs", "columns"][1] == (
        "Models / my_Package / Persist documentation", "Columns", "true")
    assert rows[*prefix, "staging_area"][1] == ("Models / my_Package / staging_area", "Add setting", "")
    assert rows["vars", "-custom_flag"][1] == ("Variables", "Custom flag", "-2")


def test_sources_and_repeated_table_and_column_names_keep_their_owners():
    doc = YamlFormDocument("""sources:
  - schema: raw
    name: landing
    tables:
      - name: orders
        columns: [{name: id, data_type: bigint}]
      - name: returns
        columns: []
  - name: warehouse
    tables:
      - name: orders
        columns: [{name: id, data_type: text}]
  - name: pending
""")
    rows = _sheet(doc, "models/sources.yml")
    for index, (source, dtype) in enumerate((("landing", "bigint"), ("warehouse", "text"))):
        owner = ("sources", index)
        table = (*owner, "tables", 0)
        column = (*table, "columns", 0)
        assert rows[owner] == ((*owner, "name"), ("Sources", "Name", source))
        for path, name in ((table, "orders"), (column, "id")):
            field, (section, setting, value) = rows[path]
            assert field == (*path, "name") and (setting, value) == ("Name", name)
            assert source in section
        assert rows[*column, "data_type"][1] == (f"Source {source} / orders / id", "Data type", dtype)
        assert rows[*owner, "tables"][1][1:] == ("Add table", "")
        assert rows[*table, "columns"][1][1:] == ("Add column", "")
    assert rows["sources", 0, "tables", 1, "columns"][1][1:] == ("Add column", "")
    assert ("sources", 2, "tables") not in rows
    assert rows["sources",][1] == ("Sources", "Add source", "")
    collection, _ = rows["sources", 0, "tables"]
    updated, new_table = doc.append_table(collection, "customers", "")
    assert _sheet(YamlFormDocument(updated))[new_table][1] == ("Source landing / Tables", "Name", "customers")


def test_legacy_table_and_named_table_both_remain_editable():
    doc = YamlFormDocument('sources: [{name: raw, tables: ["orders.us", {name: products}]}]')
    rows = _sheet(doc)
    tables = ("sources", 0, "tables")
    legacy = (*tables, 0)
    assert rows[legacy] == (legacy, ("Source raw / Tables", "Name", "orders.us"))
    assert rows[*tables, 1][0] == (*tables, 1, "name")
    assert rows[tables][0] == tables
    renamed = YamlFormDocument(doc.change("edit", rows[legacy][0], value="sales"))
    assert renamed.value(legacy) == "sales" and renamed.value((*tables, 1, "name")) == "products"


def test_versions_and_duplicate_resource_names_do_not_merge_or_steal_fields():
    doc = YamlFormDocument("""models:
  - name: events
    versions:
      - columns: [{name: occurred_at}]
        v: 1
      - v: 2
        columns: [{name: occurred_at}]
  - name: events
    description: Other
seeds: []
snapshots: [{name: history, columns: []}]
""")
    rows = _sheet(doc)
    assert rows["models", 0][1] != rows["models", 1][1]
    for index in (0, 1):
        version = ("models", 0, "versions", index)
        assert rows[version][0] == (*version, "v")
        assert f"events / v{index + 1}" in rows[*version, "columns", 0][1][0]
    for key, action in (("models", "Add model"), ("seeds", "Add seed"), ("snapshots", "Add snapshot")):
        assert rows[key,][1][1:] == (action, "")


def test_profiles_and_packages_keep_targets_and_version_constraints_distinct():
    profiles = YamlFormDocument("""my_team:
  target: dev
  outputs:
    dev: {threads: 2, dbname: analytics}
    prod: {threads: 8, dbname: reporting}
""")
    rows = _sheet(profiles, "profiles.yml")
    assert rows["my_team", "outputs", "dev", "threads"][1] == ("my_team / Outputs / dev", "Threads", "2")
    assert rows["my_team", "outputs", "prod", "dbname"][1] == ("my_team / Outputs / prod", "Database", "reporting")
    packages = YamlFormDocument("""packages:
  - package: dbt-labs/dbt_utils
    version: [">=1.0", "<2.0"]
  - version: 0.7.0
    package: dbt-labs/codegen
""")
    rows = _sheet(packages, "packages.yml")
    assert rows["packages", 0, "version", 1][1] == ("Package dbt-labs/dbt_utils", "Version", "<2.0")
    assert rows["packages", 1, "version"][1] == ("Package dbt-labs/codegen", "Version", "0.7.0")


@pytest.mark.parametrize("text", ["", "# Catalog only\n", "{}", "[]"])
def test_empty_drafts_offer_an_existing_root_to_add_to(text):
    doc = YamlFormDocument(text)
    rows = _sheet(doc)
    key = "version" if doc.kind(()) == "mapping" else None
    root, (_, action, value) = rows[()]
    assert root == () and action.startswith("Add ") and not value
    added = YamlFormDocument(doc.change("add", root, key=key, value="draft"))
    assert added.value((key if key else 0,)) == "draft"


def test_arbitrary_keys_nested_sequences_and_unnamed_records_are_not_index_paths():
    doc = YamlFormDocument('''"a.b":
  - {name: {first_name: Jane}, limits: [[1, 2], [3]]}
  - {name: {first_name: Anna}, limits: [[4]]}
  - {"": "", flags: [null, false]}
''')
    rows = _sheet(doc)
    assert rows["a.b", 0, "name", "first_name"][1][0] != rows["a.b", 1, "name", "first_name"][1][0]
    assert rows["a.b", 0, "limits", 0, 0][1][:2] != rows["a.b", 0, "limits", 1, 0][1][:2]
    assert rows["a.b", 2, ""][1][-1] == '""'
    assert rows["a.b", 2, "flags", 0][1][-1] == "null"
    for _, (section, setting, _) in rows.values():
        assert "#" not in section + setting and "[" not in section + setting


def test_previews_are_single_line_without_rewriting_the_editable_value():
    doc = YamlFormDocument('"hello\\nworld\\t{{ untouched }}' + "x" * 200 + '"')
    field, (_, _, preview) = _sheet(doc)[()]
    assert preview.startswith(r"hello\nworld\t{{ untouched }}") and preview.endswith("…")
    assert doc.value(field) == "hello\nworld\t{{ untouched }}" + "x" * 200
