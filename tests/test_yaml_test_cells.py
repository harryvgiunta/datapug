"""Plain sheet cells, using the same raw pairs as a real form draft."""
import pytest
import yaml

from datapug_dbt.yaml_form import YamlFormDocument, YamlFormError
from datapug_dbt.yaml_test_cells import TEST_NAMES, append_test_row, display_test, edit_test, table_details


def _test(source: str):
    pair = YamlFormDocument(source).test_values(("tests", 0))
    assert pair is not None
    return pair


@pytest.mark.parametrize(("raw", "label", "cell"), [
    ("not_null", "Not null", ""), ("unique", "Unique", ""),
    ("accepted_values", "Accepted values", "red, blue"), ("relationships", "Relationships", "orders.id"),
])
def test_add_builtin_by_label_or_raw_name(raw, label, cell):
    assert label in TEST_NAMES
    pair = edit_test(label, cell)
    assert pair == edit_test(raw, cell)
    assert pair == edit_test(label.lower(), cell)
    text, _ = YamlFormDocument("tests: []").put_test(("tests",), *pair)
    assert _test(text)[0] == raw
    assert display_test(*_test(text)) == (label, cell)


def test_accept_csv_without_yaml_scalar_inference():
    cell = 'yes, off, 012, 2026-01-01, true, "true", null, "null", 1, "1", 1.0, "", " a; b, ""c"" "'
    name, options = edit_test("Accepted values", cell)
    values = yaml.safe_load(options)["arguments"]["values"]
    assert values == ["yes", "off", "012", "2026-01-01", True, "true", None, "null", 1, "1", 1.0, "", ' a; b, "c" ']
    assert [type(v) for v in values[8:11]] == [int, str, float]
    assert display_test(name, options) == ("Accepted values", cell)


@pytest.mark.parametrize("nested", [False, True])
def test_changing_configured_csv_preserves_shape_types_and_extra_settings(nested):
    args = {"values": ["one", "1", 1, False, "false", 0.5, "a,b", "a; b"], "quote": False}
    options = {"arguments": args} if nested else args.copy()
    options.update(name="check_state", config={"severity": "warn", "limit": 10, "tags": ["one"],
                                             "where": 'area = "US"; valid # literal'})
    original = _test(yaml.safe_dump({"tests": [{"accepted_values": options}]}))
    label, cell = display_test(*original)
    assert '"1", 1, false, "false"' in cell and "config.severity=warn" in cell
    _, edited = edit_test(label, cell.replace("one,", "two,", 1).replace("severity=warn", "severity=error"), original)
    options["config"]["severity"] = "error"
    args["values"][0] = "two"
    assert yaml.safe_load(edited) == options
    _, primary_only = edit_test(label, "two, three", original)
    options["config"]["severity"] = "warn"
    args["values"][:] = ["two", "three"]
    assert yaml.safe_load(primary_only) == options


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("to", ["ref('orders')", '{{ ref( "orders" ) }}'])
def test_edit_relationship_preserves_reference_style_and_config(nested, to):
    args = {"to": to, "field": "order_id"}
    options = {"arguments": args} if nested else args
    options["config"] = {"where": "active = 1", "enabled": False}
    original = _test(yaml.safe_dump({"tests": [{"relationships": options}]}))
    label, cell = display_test(*original)
    assert cell.startswith("orders.order_id; ")
    _, edited = edit_test(label, cell.replace("orders.order_id", "customers.id"), original)
    args.update(to=to.replace("orders", "customers"), field="id")
    assert yaml.safe_load(edited) == options


def test_package_test_rename_keeps_original_quotes_comments_and_crlf():
    source = ("tests:\r\n- Vendor.range_check: # keep\r\n    arguments:\r\n      min: 01 # numeric\r\n"
              "      max: '10'\r\n    config: {severity: 'warn'}\r\n")
    original = _test(source)
    name, cell = display_test(*original)
    assert name == "Vendor.range_check" and 'arguments.max="10"' in cell
    assert edit_test(name, cell, original) == original
    renamed = edit_test("my_test", cell, original)
    text, _ = YamlFormDocument(source).put_test(("tests",), *renamed, index=0)
    assert text == source.replace("Vendor.range_check", "my_test")
    edited = edit_test(name, cell.replace("min=1", "min=3"), original)
    text, _ = YamlFormDocument(source).put_test(("tests",), *edited, index=0)
    assert text.count("# keep") == text.count("# numeric") == 1
    assert yaml.safe_load(text)["tests"][0][name] == {"arguments": {"min": 3, "max": "10"},
                                                   "config": {"severity": "warn"}}


def test_custom_test_settings_are_plain_literal_data():
    raw, options = edit_test("Pkg.unique", 'arguments.min=2; config.where="x, y; # tag"; flag=false')
    assert raw == "Pkg.unique"
    assert yaml.safe_load(options) == {"arguments": {"min": 2}, "config": {"where": "x, y; # tag"}, "flag": False}


@pytest.mark.parametrize("test", [
    "relationships: {arguments: {to: \"source('app', 'orders')\", field: id}}",
    "accepted_values: {values: [a], arguments: {values: [b]}}",
    "accepted_values: {values: [a, {x: y}]}",
    "pkg.check: {arguments: {filters: [{flag: false}]}}",
    "unique: {config: {meta: {team: data}}}",
])
def test_complex_options_are_informative_and_rename_only(test):
    original = _test("tests:\n- " + test)
    label, cell = display_test(*original)
    assert "Fields:" in cell and "{" not in cell
    assert edit_test("pkg.other", cell, original) == ("pkg.other", original[1])
    with pytest.raises(YamlFormError, match="Fields"):
        edit_test(label, "config.severity=warn", original)


@pytest.mark.parametrize(("name", "cell"), [
    ("", ""), ("bad name", ""), ("a.b.c", ""), ("Relationships", "orders"),
    ("relationships", "ref('orders').id"), ("relationships", "orders.id.extra"),
    ("Accepted values", ""), ("accepted_values", 'a, "b'), ("accepted_values", '"a"oops, b'),
    ("accepted_values", "a,,b"), ("accepted_values", "a,"), ("accepted_values", "[a, b]"),
    ("accepted_values", "1e999"), ("accepted_values", "x; values=y"),
    ("Unique", "{config: {severity: warn}}"), ("Unique", "config.limit=1; config.limit=2"),
    ("pkg.check", "config=1"), ("pkg.check", "key="), ("pkg.check", "a=1;"), ("pkg.check", "a=1\nb=2"),
])
def test_bad_plain_entries_are_rejected(name, cell):
    with pytest.raises(YamlFormError):
        edit_test(name, cell)


def test_no_silent_scalar_type_changes_or_config_deletion():
    original = _test("tests: [{unique: {config: {limit: 1}}}]")
    for cell in ("", "config.limit=abc", 'config.limit="1"'):
        with pytest.raises(YamlFormError, match="Fields"):
            edit_test("Unique", cell, original)


def test_sheet_row_resolves_full_resource_names_and_preserves_versions_and_source_scope():
    source = ('# keep\r\nmodels: [{name: orders, versions: [{v: 1}, {v: 2, columns: [{name: id, tests: [unique]}]}]}]\r\n'
              'sources: [{name: raw, tables: [{name: orders, description: "keep"}]}]\r\n')
    text, path = append_test_row(YamlFormDocument(source), 'orders v2', 'id', 'not_null', '', tests={})
    assert text == source.replace('[unique]', '[unique, not_null]')
    assert path == ('models', 0, 'versions', 1, 'columns', 0, 'tests', 1)
    after, path = append_test_row(YamlFormDocument(text), 'raw.orders', 'off', 'pkg.manual', '', tests={})
    assert path == ('sources', 0, 'tables', 0, 'columns', 0, 'data_tests', 0)
    expected = yaml.safe_load(text)
    expected['sources'][0]['tables'][0]['columns'] = [{'name': 'off', 'data_tests': ['pkg.manual']}]
    assert yaml.safe_load(after) == expected


@pytest.mark.parametrize(('rows', 'column'), [
    ('[{name: orders}, {name: orders}]', 'id'),
    ('[{name: orders, columns: [{name: id}, {name: id}]}]', 'id'),
    ('[{name: different}]', 'id'),
    ('[{name: orders}]', ''),
    ('[{name: orders, columns: [{name: id, tests: [unique]}]}]', 'id'),
    ('[{name: orders, columns: [{name: id, tests: broken}]}]', 'id'),
    ('[{name: orders, columns: [{name: id, tests: [], data_tests: []}]}]', 'id'),
])
def test_sheet_row_rejects_ambiguous_missing_or_duplicate_target(rows, column):
    with pytest.raises(YamlFormError):
        append_test_row(YamlFormDocument('models: ' + rows), 'orders', column, 'Unique', '', tests={})


def test_partial_suggestion_is_free_text_only_with_explicit_submit():
    doc = YamlFormDocument('models: [{name: orders}]')
    with pytest.raises(YamlFormError):
        append_test_row(doc, 'orders', 'sku', 'not_n', '', tests={}, explicit=False)
    text, _ = append_test_row(doc, 'orders', 'sku', 'not_n', '', tests={})
    assert yaml.safe_load(text)['models'][0]['columns'] == [{'name': 'sku', 'data_tests': ['not_n']}]


def test_source_table_details_are_literal_even_for_yaml_looking_text():
    assert table_details(" ") == ""
    assert yaml.safe_load(table_details("off")) == {"identifier": "off"}
    details = table_details('identifier=001; description="Orders, active; #1"; loaded_at_field=created_at')
    text, path = YamlFormDocument("tables: [] # catalog").append_table(("tables",), "orders", details)
    assert "# catalog" in text and path == ("tables", 0)
    assert yaml.safe_load(text)["tables"] == [{"name": "orders", "identifier": "001", "description": "Orders, active; #1",
                                              "loaded_at_field": "created_at"}]


@pytest.mark.parametrize("value", ["name=x", "identifier=", "identifier=x; identifier=y", "{identifier: x}", "x\ny"])
def test_reject_ambiguous_or_invalid_table_details(value):
    with pytest.raises(YamlFormError):
        table_details(value)
