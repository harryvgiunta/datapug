"""Project variable names as offline, one-edit dbt Jinja completions."""
from __future__ import annotations

import asyncio

import pytest

from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug.tui.app import DataPugApp
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_argument_completion import accept, offer
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, workspace

pytestmark = pytest.mark.intellisense


@pytest.fixture(scope="module")
def index(tmp_path_factory):
    home = project(tmp_path_factory.mktemp("variable-completion"), extra={"vars": {
        "report_date": "private value", "region": 42, "owner's name": None,
    }})
    return DbtIndex(DbtFiles(home), {}, include_artifact=False)


def test_root_vars_candidates_never_include_foreign_scope_or_values(tmp_path):
    home = project(tmp_path)
    put(home, 'dependencies.yml', 'packages: [{package: org/other}]')
    put(home, 'vars.yml', '''vars:
  shared: PRIVATE_VALUE
  demo: {local: PRIVATE_VALUE}
  other: {hidden: PRIVATE_VALUE, nested: "{{ var('PRIVATE_VALUE') }}"}
  mapping: {PRIVATE_KEY: PRIVATE_VALUE}
''')
    put(home, 'models/schema.yml', '''note: "{{ var('hidden') }}"''')
    index = DbtIndex(DbtFiles(home), {}, include_artifact=False)
    result = offer(index, '{{ var(^')
    assert {item.label: item.detail for item in result.items} == dict.fromkeys(('shared', 'local', 'mapping'), 'vars.yml')
    assert 'PRIVATE' not in repr(result.items)


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("spacing", ["", " "])
def test_bare_var_offers_names_alongside_the_function(index, manual, spacing):
    marked = "select {{" + spacing + "var^"
    result = offer(index, marked, manual=manual)
    variables = {item.label: item.detail for item in result.items if item.kind == "variable"}
    assert variables == dict.fromkeys(["report_date", "region", "owner's name"], "dbt_project.yml")
    assert accept(index, marked, "var") == marked[:-1] + "(^)"
    assert accept(index, marked, "report_date") == marked[:-1] + "('report_date') }}^"


@pytest.mark.parametrize(("marked", "expected"), [
    ("from {{var(^", "from {{var('report_date') }}^"),
    ("{{var('^", "{{var('report_date') }}^"),
    ("{{var(Rep^", "{{var('report_date') }}^"),
    ('{{ var("port^', '{{ var("report_date") }}^'),
    ('{{- var("re^stale"  ) -}}; -- keep', '{{- var("report_date"  ) -}}^; -- keep'),
    ("select {{ var('re^) } WHERE true", "select {{ var('report_date') }}^ WHERE true"),
    ("select {{var^ -}} as author", "select {{var('report_date') -}}^ as author"),
    ("{{var^('old', 42) }}", "{{var('report_date'^, 42) }}"),
    ('{{ var("re^obsolete" , {"key": [1, 2]}) }}', '{{ var("report_date"^ , {"key": [1, 2]}) }}'),
    ("{{ var('re^', fallback", "{{ var('report_date'^, fallback"),
    ("{{ var('re^') | lower }}", "{{ var('report_date'^) | lower }}"),
    ("{{ var('re^') + increment", "{{ var('report_date'^) + increment"),
    ("{{var^ | lower }}", "{{var('report_date')^ | lower }}"),
    ("select {{ var('re^\nFROM t", "select {{ var('report_date') }}^\nFROM t"),
    ("{{ ref(var('re^')) }}", "{{ ref(var('report_date'^)) }}"),
    ("{% if var('re^') %}", "{% if var('report_date'^) %}"),
])
def test_variable_edit_preserves_authored_surroundings(index, marked, expected):
    assert accept(index, marked, "report_date") == expected


def test_variable_name_is_escaped_for_the_authored_quote(index):
    assert accept(index, "{{ var('own^", "owner's name") == "{{ var('owner\\'s name') }}^"
    assert accept(index, '{{ var("own^', "owner's name") == '{{ var("owner\'s name") }}^'


@pytest.mark.parametrize("marked", [
    "{{ var('report_date', ^", "{{ var('region', 're^') }}", "{{ env_var('re^') }}",
    "{{ pkg.var('re^') }}", "{{ builtins.var('re^') }}", "{{ text | var('re^') }}",
    "{{ 'var(re^)' }}", "{% macro var(re^) %}", "{# {{var^ #}", "{% raw %}{{var^ {% endraw %}",
    "select '{{var^'", 'select "{{var^"', "select $tag${{var^$tag$", "-- {{var^",
    "select /* {{var^ */ 1", "select var('re^')", "{{ variable^ }}",
])
def test_no_variable_names_outside_a_direct_name_slot(index, marked):
    result = offer(index, marked, manual=True)
    assert result is None or not any(item.kind == "variable" for item in result.items)


def test_real_editor_types_bare_var_accepts_and_undoes_once(tmp_path):
    home = project(tmp_path, extra={"vars": {"report_date": "never inserted"}})
    path = "models/report.sql"
    put(home, path, "select ")
    app = DataPugApp(workspace(tmp_path))

    async def scenario():
        async with app.run_test(size=(140, 45)) as pilot:
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), path)
            await feedback_ready(app, pilot)
            editor, palette = app.editor, app.palette
            editor.focus()
            editor.move_cursor((0, len("select ")))
            await pilot.press(*"{{var")
            await pilot.pause()
            assert palette.suggestions_visible and "var" in palette.view.labels
            palette.highlighted = palette.view.labels.index("report_date")
            accept = app.session.completion_keys["completion_accept"]
            await pilot.press(accept)
            assert editor.text == "select {{var('report_date') }}"
            await pilot.press("ctrl+z")
            assert editor.text == "select {{var"
            await pilot.press("(")
            await pilot.pause()
            assert palette.suggestions_visible and "report_date" in palette.view.labels
            await pilot.press('"', *"rep", "ctrl+space")
            assert palette.suggestions_visible and palette.view.labels == ["report_date"]
            await pilot.press(accept)
            assert editor.text == 'select {{var("report_date") }}'
            await pilot.press("ctrl+z")
            assert editor.text == 'select {{var("rep'
            assert not app.session.history

    asyncio.run(scenario())
