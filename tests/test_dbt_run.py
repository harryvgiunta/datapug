import asyncio
import json
import os
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from jinja2 import Environment

from datapug_dbt import dbt_run as runtime
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles, file_revision
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_lineage import GraphSelectionSpec, LineageGraph, resolve_execution_scope_via_dbt_ls
from datapug_dbt.dbt_profiles import DbtTargetSettings


_MODEL = "models/report.sql"
_SQL = "select 1\n"
_CURRENT = "00d8a188-2308-48cb-934a-59246a07bea7"
_OLD = "a16be188-2408-48cb-934a-59246a07bea7"
_MANIFEST_SCHEMA = "https://schemas.getdbt.com/dbt/manifest/v12.json"
_RESULTS_SCHEMA = "https://schemas.getdbt.com/dbt/run-results/v6.json"


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("DBT_PROFILES_DIR", str(tmp_path))
    (tmp_path / "dbt_project.yml").write_text("name: demo\nprofile: demo\n", encoding="utf-8")
    (tmp_path / "profiles.yml").write_text(
        "demo:\n  target: dev\n  outputs:\n    dev:\n      type: postgres\n", encoding="utf-8"
    )
    (tmp_path / "models").mkdir()
    (tmp_path / _MODEL).write_bytes(_SQL.encode())
    return tmp_path


def _plan(project, command, *, model=True, **options):
    return runtime.prepare_dbt_run(str(project), _MODEL if model else "",
                                   file_revision(_SQL) if model else "", DbtTargetSettings(str(project / "profiles.yml")),
                                   command, **options)


def _event(events, name, code, *, invocation=_CURRENT, **data):
    events.feed(json.dumps({"info": {"name": name, "code": code, "invocation_id": invocation,
                                     "msg": "do not display: some-secret"}, "data": data}).encode())


def _artifacts(run, *, invocation=_CURRENT, raw=_SQL.strip(), extra=(), model_result=None):
    run.artifact_dir.mkdir(parents=True, exist_ok=True)
    model = {"unique_id": "model.demo.report", "name": "report", "resource_type": "model", "package_name": "demo",
             "original_file_path": _MODEL.replace("/", "\\"), "raw_code": raw, "compiled_code": "select 1 as compiled",
             "compiled": True}
    nodes = {model["unique_id"]: model}
    rows = [{"unique_id": model["unique_id"], "status": "success", **(model_result or {})}]
    for node, row in extra:
        nodes[node["unique_id"]] = node
        rows.append({"unique_id": node["unique_id"], **row})
    manifest = {"metadata": {"invocation_id": invocation, "dbt_schema_version": _MANIFEST_SCHEMA,
                             "project_name": "demo", "adapter_type": "postgres"}, "nodes": nodes}
    results = {"metadata": {"invocation_id": invocation, "dbt_schema_version": _RESULTS_SCHEMA},
               "args": {"profile": "demo", "target": "dev", "profiles_dir": str(run.target.profiles_dir), "which": run.verb},
               "results": rows}
    for name, data in (("manifest.json", manifest), ("run_results.json", results)):
        (run.artifact_dir / name).write_text(json.dumps(data), encoding="utf-8")


def test_runtime_override_with_spaces_and_no_silent_fallback(project):
    environment = project / "custom env"
    if os.name == "nt":
        executable = environment / "Scripts" / "dbt.exe"
        executable.parent.mkdir(parents=True)
        shutil.copyfile(sys.executable, executable)
        batch = environment / "run dbt.cmd"
        batch.write_text("@echo off\n", encoding="utf-8")
        with pytest.raises(DbtError, match="override"):
            runtime.find_dbt_runtime(project, str(batch))
    else:
        executable = environment / "bin" / "dbt"
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        executable.chmod(0o755)
    assert runtime.find_dbt_runtime(project, "custom env").argv == (str(executable),)
    assert runtime.find_dbt_runtime(project, str(executable.relative_to(project))).argv == (str(executable),)
    with pytest.raises(DbtError, match="override"):
        runtime.find_dbt_runtime(project, "missing env/dbt")


def test_sqlite_runtime_follows_resolved_target_and_explicit_override(project, monkeypatch):
    (project / "profiles.yml").write_text(
        "demo:\n  target: local\n  outputs:\n    local: {type: sqlite}\n    remote: {type: postgres}\n")
    tools = project / "tools"
    uv = tools / ("uv.exe" if os.name == "nt" else "uv")
    custom = tools / ("dbt-custom.exe" if os.name == "nt" else "dbt-custom")
    monkeypatch.setattr(os, "get_exec_path", lambda: [str(tools)])
    monkeypatch.setattr(runtime, "_native_dbt", lambda path: path in {uv, custom})

    def preview(target="", override=""):
        return runtime.prepare_dbt_run(str(project), "", "", DbtTargetSettings(override=target), "show",
                                       preview_sql="select 1", runtime_path=override)

    auto = preview()
    assert auto.target.name == "local" and auto.runtime.argv[0] == str(uv)
    assert auto.runtime == runtime.find_dbt_runtime(project, runtime.SQLITE_UV_RUNTIME)
    assert preview(override=str(custom)).runtime.argv == (str(custom),)
    remote = preview("remote")
    assert remote.target.name == "remote" and remote.runtime.label == "Bundled dbt Core"
    assert preview("remote", override=runtime.UV_RUN_DBT_RUNTIME).runtime.argv == (str(uv), "run", "dbt")
    monkeypatch.setattr(runtime, "_native_dbt", lambda path: False)
    with pytest.raises(DbtError, match="Install uv"):
        preview()


@pytest.mark.parametrize("active", ["VIRTUAL_ENV", "CONDA_PREFIX"])
def test_uv_automatic_and_explicit_environment_choices(project, monkeypatch, active):
    uv = project / "my tools" / ("uv.exe" if os.name == "nt" else "uv")
    dbt = "Scripts/dbt.exe" if os.name == "nt" else "bin/dbt"
    local, chosen = project / ".venv", project / "chosen env"
    available = {uv, local / dbt}
    monkeypatch.setattr(os, "get_exec_path", lambda: ["", ".", str(uv.parent)])
    monkeypatch.setattr(runtime, "_native_dbt", available.__contains__)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.setenv(active, str(chosen))
    prefix = (str(uv), "run", "dbt")
    # Default auto-detection prefers the project's local .venv and does not hijack with uv run dbt.
    assert _plan(project, "run").runtime.argv == (str(local / dbt),)
    # Without local .venv, an active environment containing dbt is chosen.
    available.remove(local / dbt)
    available.add(chosen / dbt)
    assert _plan(project, "run").runtime.argv == (str(chosen / dbt),)
    available.add(local / dbt)
    # Explicit "Use uv run dbt" option selects uv run dbt and scrubs ambient venv/uv project vars.
    uv_plan = _plan(project, "run", runtime_path="uv run dbt")
    assert uv_plan.runtime.argv == prefix and uv_plan.runtime.uv_run is True
    monkeypatch.setenv("UV_PROJECT", "/other/project")
    monkeypatch.setenv("UV_ENV_FILE", "/other/.env")
    uv_env = uv_plan._env()
    assert active not in uv_env and "UV_PROJECT" not in uv_env and "UV_ENV_FILE" not in uv_env
    assert uv_env["UV_NO_ENV_FILE"] == "1" and uv_env["UV_WORKING_DIR"] == str(project)
    # Project .datapug.toml opt-in also enables uv run dbt unless overridden.
    config = project / ".datapug.toml"
    config.write_text('[tasks]\nlint = ["ruff", "check"]\n[dbt]\nruntime = ["uv", "run", "dbt"]\n')
    assert _plan(project, "build").runtime.argv == prefix
    assert _plan(project, "run", runtime_path=".venv").runtime.argv == (str(local / dbt),)
    available.remove(uv)
    with pytest.raises(DbtError, match="uv on PATH"):
        _plan(project, "run")
    config.unlink()
    monkeypatch.delenv(active)
    assert _plan(project, "run").runtime.argv == (str(local / dbt),)


@pytest.mark.parametrize("setting", ['["uv", "run", "dbt", "--target", "prod"]', '["./uv", "run", "dbt"]',
                                      '"dbt; echo unsafe"', '['])
def test_project_runtime_cannot_supply_code_or_flags(project, setting):
    (project / ".datapug.toml").write_text(f"[dbt]\nruntime = {setting}\n")
    with pytest.raises(DbtError, match=r"\.datapug\.toml"):
        _plan(project, "run")


@pytest.mark.parametrize("command", ["debug", "deps"])
def test_setup_commands_without_profile_do_not_guess_sqlite(project, monkeypatch, command):
    (project / "profiles.yml").unlink()
    monkeypatch.setattr(runtime, "_native_dbt", lambda path: False)
    run = _plan(project, command, model=False)
    assert run.target is None and run.runtime.label == "Bundled dbt Core"
    if command == "debug":
        assert run.args[run.args.index("--profiles-dir") + 1] == str(project)
    else:
        assert "--profiles-dir" not in run.args


@pytest.fixture
def saved_test(project):
    path = "checks/reports/current.sql"
    (project / "dbt_project.yml").write_text("name: demo\nprofile: demo\ntest-paths: [checks]\n")
    (project / path).parent.mkdir(parents=True)
    (project / path).write_bytes(_SQL.encode())
    return path


def _test_preview(project, path, sql, **options):
    return runtime.prepare_dbt_test_preview(str(project), path, sql, DbtTargetSettings(), **options)


def test_singular_preview_binds_only_literal_relation_calls(project, saved_test):
    sql = ("select '{{ secret }}' as note, qty from {{ ref('metrics', 'counts', version=2) }} as a "
           "join {{ source('raw', 'items') }} as b on a.id = b.id -- {{ run_query('no') }}\n;")
    run = _test_preview(project, saved_test, sql, limit=2)
    assert (run.verb, run.model_path, run.preview_sql, run.limit) == ('show', saved_test, sql, 2)
    assert run.source_revision == file_revision(_SQL) and run.selector == ''
    # A project's own ref macro must not override the builtin. Real SQL execution
    # checks the resulting bindings and that the opaque SQL string survived.
    relations = {('metrics', 'counts', 2): '"model alias"', ('raw', 'items'): '"source alias"'}
    inline = run.args[run.args.index('--inline') + 1]
    sql = Environment().from_string(inline).render(
        execute=True, secret='wrong', modules={'re': re},
        builtins={'ref': lambda package, name, version: relations[package, name, version],
                  'source': lambda source, name: relations[source, name]})
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('create table "model alias" as select 7 as id, 9 as qty')
        db.execute('create table "source alias" as select 7 as id')
        assert db.execute(sql).fetchall() == [('{{ secret }}', 9)]


def test_singular_preview_renders_safe_variables_before_sql_validation(project, saved_test):
    sql = "{{ config(tags=['audit']) }}\nselect {{ var('minimum', 1) }} from {{ ref('counts') }};"
    run = _test_preview(project, saved_test, sql, vars_override='{minimum: 19}')
    rendered = Environment().from_string(run.args[run.args.index('--inline') + 1]).render(
        execute=True, modules={'re': re}, builtins={'ref': lambda name: 'main."actual counts"'})
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('create table "actual counts" as select 1')
        assert db.execute(rendered).fetchall() == [(19,)]
    with pytest.raises(DbtError, match='one compiled query'):
        _test_preview(project, saved_test, sql, vars_override='{minimum: "1; delete from items; select 1"}')


def test_singular_preview_checks_the_selected_adapter_dialect(project, saved_test, monkeypatch):
    (project / 'profiles.yml').write_text('demo: {target: dev, outputs: {dev: {type: postgres}, local: {type: sqlite}}}')
    sql = 'select 7 as value -- comment\r; delete from records'
    with pytest.raises(DbtError, match='one compiled query'):
        _test_preview(project, saved_test, sql)
    monkeypatch.setattr(runtime, 'find_dbt_runtime', lambda *args, **kwargs: runtime.DbtRuntime('test', ('dbt',)))
    run = runtime.prepare_dbt_test_preview(str(project), saved_test, sql, DbtTargetSettings(override='local'))
    rendered = Environment().from_string(run.args[run.args.index('--inline') + 1]).render()
    with closing(sqlite3.connect(':memory:')) as db:
        assert db.execute(rendered).fetchall() == [(7,)]


@pytest.mark.parametrize('relation', ['reports; drop table orders', 'main."orders" where 1=0', '"broken'])
def test_singular_preview_refuses_nonrelation_adapter_output(project, saved_test, relation):
    def fail(message):
        raise DbtError(message)

    run = _test_preview(project, saved_test, "select * from {{ ref('orders') }}")
    with pytest.raises(DbtError, match='existing SQL relation'):
        Environment().from_string(run.args[run.args.index('--inline') + 1]).render(
            execute=True, modules={'re': re}, builtins={'ref': lambda name: relation},
            exceptions={'raise_compiler_error': fail})


@pytest.mark.parametrize('sql', [
    "select 1; delete from orders", "with d as (delete from orders returning *) select * from d",
    "select * into archive from {{ ref('orders') }}", "select * from {{ project_macro() }}",
    "select * from {{ ref(var('name', 'orders')) }}", "select 1 {{ ref('orders') }} archive",
    "select 'ab\0c'",
])
def test_singular_preview_refuses_unreviewable_queries(project, saved_test, sql):
    with pytest.raises(DbtError):
        _test_preview(project, saved_test, sql)


@pytest.mark.parametrize('path', ['models/report.sql', 'checks/generic/helper.sql', 'checks/fixtures/data.sql', 'tests/moved.sql'])
def test_singular_preview_requires_current_inventory(project, saved_test, path):
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_bytes(_SQL.encode())
    with pytest.raises(DbtError, match='singular SQL test'):
        _test_preview(project, path, _SQL)


def test_singular_preview_rechecks_target_and_source_before_launch(project, saved_test):
    plan = _test_preview(project, saved_test, 'select 9')
    (project / 'profiles.yml').write_text('demo: {target: dev, outputs: {dev: {type: duckdb}}}')
    with pytest.raises(DbtError, match='profile changed'):
        asyncio.run(plan.execute())
    plan = _test_preview(project, saved_test, 'select 9')
    (project / saved_test).write_text('select 42')
    with pytest.raises(DbtError, match='test file changed'):
        asyncio.run(plan.execute())


def test_singular_preview_applies_inline_and_row_limits(project, saved_test):
    with pytest.raises(DbtError, match='limit'):
        _test_preview(project, saved_test, _SQL, limit=101)
    with pytest.raises(DbtError, match='too long'):
        _test_preview(project, saved_test, "select '" + '\\' * 15_000 + "'")


@pytest.mark.parametrize('path', ['', _MODEL])
def test_authored_preview_renders_only_supplied_selection(project, path):
    # The saved model and stale compiled artifact must never replace selected editor SQL.
    (project / _MODEL).write_text('select 999 as value')
    (project / 'target').mkdir()
    (project / 'target/manifest.json').write_text('{"compiled_code": "select 888 as value"}')
    sql = "select '{{ run_query(\"delete from items\") }}' as note, 7 as value;"
    run = runtime.prepare_dbt_query_preview(str(project), path, sql, DbtTargetSettings(), limit=1)
    rendered = Environment().from_string(run.args[run.args.index('--inline') + 1]).render()
    with closing(sqlite3.connect(':memory:')) as db:
        assert db.execute(rendered).fetchall() == [('{{ run_query("delete from items") }}', 7)]
    assert run.source_revision == (file_revision('select 999 as value') if path else '')
    assert run.verb == 'show' and '--select' not in run.args and run.preview_sql == sql


@pytest.mark.parametrize('overrides, expected', [('', 'package'), ('{label: override}', 'override')])
def test_named_cte_renders_authored_context_before_selecting_dependencies(project, overrides, expected):
    (project / 'vars.yml').write_text('vars: {label: global, demo: {label: package, upstream: kept}}')
    model = ("{% set upstream = var('upstream') %}\n"
             "with omitted as (select * from {{ ref('missing') }}),\n"
             "kept as (select id from {{ ref('metrics', 'counts', version=2) -}}),\n"
             '"Report CTE" as (select a.id, \'{{ var("label") }}\' as label '
             "from {% if upstream %}{{ upstream }}{% endif %} a "
             "join {{ source('raw', 'items') }} b on a.id=b.id where a.id in ("
             "{% for n in [2, 3] %}{{ n }}{% if not loop.last %}, {% endif %}{% endfor %})),")
    run = runtime.prepare_dbt_query_preview(str(project), _MODEL, model, DbtTargetSettings(),
                                            cte_name='"Report CTE"', vars_override=overrides, limit=1)
    # Omitted refs must not even be requested from dbt during inline compilation.
    inline = run.args[run.args.index('--inline') + 1]
    rendered = Environment().from_string(inline).render(execute=True, modules={'re': re}, builtins={
        'ref': lambda package, name, version: {('metrics', 'counts', 2): 'counts'}[package, name, version],
        'source': lambda source, name: {('raw', 'items'): 'items'}[source, name]})
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('create table counts as select 1 as id union all select 2')
        db.execute('create table items as select 2 as id')
        assert db.execute(rendered).fetchall() == [(2, expected)]


def test_named_cte_inline_limit_applies_to_selected_sql(project):
    model = "with wanted as (select {{ 2 + 3 }}), other as (select '" + 'x' * 25_000 + "') select * from other"
    run = runtime.prepare_dbt_query_preview(str(project), '', model, DbtTargetSettings(), cte_name='wanted')
    rendered = Environment().from_string(run.args[run.args.index('--inline') + 1]).render()
    with closing(sqlite3.connect(':memory:')) as db:
        assert db.execute(rendered).fetchall() == [(5,)]
    with pytest.raises(DbtError, match='limit'):
        runtime.prepare_dbt_query_preview(str(project), '', model, DbtTargetSettings(), cte_name='other')


@pytest.mark.parametrize('model', [
    "with target as (select 1) select * from target; select 2",
    "with writes as (delete from items returning *), target as (select * from writes) select 1",
    "with only_cte as (select 1) select 2",
    "with target as (select '{{ project_macro() }}') select 1",
    "with target as (select * from {{ ref(var('model', 'items')) }}) select 1",
    "with target as (select {{ ref('items') }}) select 1",
    "with target as (select * from {{ ref('items') }}()) select 1",
    "with target as (select * from {{- ref('items') }}) select 1",
])
def test_named_cte_rejects_unsafe_or_unresolved_model(project, model):
    with pytest.raises(DbtError, match='Preview CTE|relation'):
        runtime.prepare_dbt_query_preview(str(project), _MODEL, model, DbtTargetSettings(), cte_name='target')


@pytest.mark.parametrize('path', ['', _MODEL, 'checks/reports/current.sql'])
def test_authored_preview_preserves_opaque_jinja_with_dynamic_sql(project, saved_test, path):
    query = ("{{ config(materialized='table', post_hook='{{ dangerous() }}') }} select {{ 40 + 2 }} as answer, "
             "'{{ untouched }}' as literal, '{% endraw %}' as raw, '{{ a }}''{{ b }}' as escaped "
             "/* {{ run_query('delete from items') }} */ -- {% invalid %}\n")
    run = runtime.prepare_dbt_query_preview(str(project), path, query, DbtTargetSettings())
    rendered = Environment().from_string(run.args[run.args.index('--inline') + 1]).render()
    assert "/* {{ run_query('delete from items') }} */ -- {% invalid %}" in rendered
    with closing(sqlite3.connect(':memory:')) as db:
        assert db.execute(rendered).fetchall() == [(42, '{{ untouched }}', '{% endraw %}', "{{ a }}'{{ b }}")]


def test_singular_preview_preserves_dynamic_sql_and_opaque_comment(project, saved_test):
    run = _test_preview(project, saved_test, "select {{ var('x', 0) }} as n -- {{ run_query('no') }}\n")
    rendered = Environment().from_string(run.args[run.args.index('--inline') + 1]).render()
    assert "-- {{ run_query('no') }}" in rendered
    with closing(sqlite3.connect(':memory:')) as db:
        assert db.execute(rendered).fetchall() == [(0,)]


def test_authored_preview_restores_opaque_identifiers_dollar_strings_and_loop_copies(project):
    query = ('select {{ 42 }} as "{{ column }}", $value${{ secret }}$value$ as text, '
             "{% for n in [1, 2] %}'{{ untouched }}' as value{{ n }}{% if not loop.last %}, {% endif %}{% endfor %}")
    run = runtime.prepare_dbt_query_preview(str(project), '', query, DbtTargetSettings())
    rendered = Environment().from_string(run.args[run.args.index('--inline') + 1]).render()
    from datapug.sql import lex_sql

    opaque = [token.text for token in lex_sql(rendered, dialect='postgres')
              if token.kind in {'quoted_identifier', 'string', 'dollar_string'}]
    assert opaque == ['"{{ column }}"', '$value${{ secret }}$value$', "'{{ untouched }}'", "'{{ untouched }}'"]


@pytest.mark.parametrize('expansion', ['--', '/*', "'", '"'])
def test_authored_preview_rejects_jinja_crossing_opaque_sql_boundaries(project, expansion):
    query = "select {{ var('prefix') }}'{{ untouched }}' as literal"
    with pytest.raises(DbtError):
        runtime.prepare_dbt_query_preview(str(project), '', query, DbtTargetSettings(),
                                          vars_override=json.dumps({'prefix': expansion}))


def test_authored_preview_opaque_placeholders_cannot_collide_with_user_data(project, monkeypatch):
    from datapug_dbt import dbt_preview

    class Nonce:
        hex = 'fixed'

    monkeypatch.setattr(dbt_preview, 'uuid4', Nonce)
    query = "select {{ 42 }} as answer, 'datapug_opaque_fixed_0_ {{ untouched }}' as literal"
    run = runtime.prepare_dbt_query_preview(str(project), '', query, DbtTargetSettings())
    rendered = Environment().from_string(run.args[run.args.index('--inline') + 1]).render()
    with closing(sqlite3.connect(':memory:')) as db:
        assert db.execute(rendered).fetchall() == [(42, 'datapug_opaque_fixed_0_ {{ untouched }}')]


def test_authored_model_preview_ignores_materialization_and_hooks(project):
    (project / 'dbt_project.yml').write_text('name: demo\nprofile: demo\nvars: {minimum: 2}\n')
    sql = ("{{ config(materialized='table', pre_hook='delete from items', tags=['preview']) }}\n"
           "{% set floor = var('minimum') %}"
           "select a.id from {{ ref('report') }} a join {{ source('raw', 'items') }} b on a.id=b.id "
           "where a.id > {{ floor }}")
    run = runtime.prepare_dbt_query_preview(str(project), _MODEL, sql, DbtTargetSettings(),
                                            vars_override='{minimum: 3}')
    rendered = Environment().from_string(run.args[run.args.index('--inline') + 1]).render(
        execute=True, modules={'re': re}, builtins={'ref': lambda name: 'main.items',
                                                  'source': lambda source, name: 'main.items'})
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('create table items (id integer)')
        db.executemany('insert into items values (?)', [(2,), (3,), (4,)])
        assert db.execute(rendered).fetchall() == [(4,)]
        assert db.execute('select count(*) from items').fetchone() == (3,)


@pytest.mark.parametrize('sql', [
    'delete from items', 'select 1; drop table items',
    'with removed as (delete from items returning *) select * from removed',
    "{{ config(pre_hook=run_query('delete from items')) }} select 1",
    "{{ run_query('delete from items') }} select 1", "{{ adapter.execute('delete from items') }} select 1",
    "{% do run_query('delete from items') %} select 1", "select {{ project_macro() }}",
    "select * from {{ ref(var('table')) }}",
])
def test_authored_preview_rejects_writes_and_executable_templates(project, sql):
    with pytest.raises(DbtError):
        runtime.prepare_dbt_query_preview(str(project), _MODEL, sql, DbtTargetSettings())


def test_authored_preview_validates_sql_after_variable_rendering(project):
    with pytest.raises(DbtError, match='one compiled query'):
        runtime.prepare_dbt_query_preview(str(project), '', "select {{ var('value') }}", DbtTargetSettings(),
                                          vars_override='{value: "1; delete from items; select 1"}')


def test_authored_preview_preserves_singular_test_identity(project, saved_test):
    run = runtime.prepare_dbt_query_preview(str(project), saved_test, 'select 9', DbtTargetSettings())
    assert run.singular_test and run.model_path == saved_test and run.verb == 'show'
    (project / saved_test).write_text('select 42')
    with pytest.raises(DbtError, match='test file changed'):
        asyncio.run(run.execute())


@pytest.mark.parametrize('path', ['', _MODEL])
@pytest.mark.parametrize('changed', ['profile', 'project'])
def test_authored_preview_rechecks_target_provenance(project, path, changed):
    (project / 'profiles.yml').write_text(
        'demo: {target: dev, outputs: {dev: {type: postgres}, alternate: {type: duckdb}}}')
    run = runtime.prepare_dbt_query_preview(str(project), path, 'select 9',
                                            DbtTargetSettings(override='alternate'))
    assert run.target.name == 'alternate' and run.target.adapter == 'duckdb'
    if changed == 'profile':
        (project / 'profiles.yml').write_text('demo: {target: alternate, outputs: {alternate: {type: postgres}}}')
    else:
        (project / 'dbt_project.yml').write_text('name: demo\nprofile: elsewhere\n')
    with pytest.raises(DbtError, match='profile changed|dbt_project.yml changed'):
        asyncio.run(run.execute())


def test_authored_preview_rechecks_saved_model_before_launch(project):
    run = runtime.prepare_dbt_query_preview(str(project), _MODEL, 'select 9', DbtTargetSettings())
    (project / _MODEL).write_text('select 42')
    with pytest.raises(DbtError, match='model changed'):
        asyncio.run(run.execute())


@pytest.mark.parametrize("command", ["build-test", "test-file"])
def test_saved_test_selection_builds_only_requested_graph(project, saved_test, monkeypatch, command):
    run = runtime.prepare_dbt_run(str(project), saved_test, file_revision(_SQL), DbtTargetSettings(), command)
    assert run.model_path == saved_test and run.source_revision == file_revision(_SQL)
    test_id, foreign = "test.demo.current", "test.other.current"
    parent, base, unrelated = "model.demo.report", "model.other.base", "model.demo.unrelated"
    sibling = "test.demo.sibling"
    calls = []

    async def execute(plan, args, events):
        calls.append(plan.verb)
        if plan.verb == "parse":
            plan.artifact_dir.mkdir()
            nodes = {key: {"resource_type": key.split(".")[0], "package_name": key.split(".")[1], "original_file_path": path}
                     for key, path in ((test_id, saved_test), (foreign, saved_test), (sibling, "checks/sibling.sql"),
                                       (parent, _MODEL), (base, "models/base.sql"), (unrelated, "models/unrelated.sql"))}
            manifest = {"metadata": {"invocation_id": _CURRENT, "dbt_schema_version": _MANIFEST_SCHEMA, "project_name": "demo"},
                        "nodes": nodes, "parent_map": {test_id: [parent], parent: [base], base: [], sibling: [base],
                                                       foreign: [unrelated], unrelated: []}}
            (plan.artifact_dir / "manifest.json").write_text(json.dumps(manifest))
            _event(events, "MainReportVersion", "A001")
        else:
            assert args[args.index("--indirect-selection") + 1] == "empty"
            expected = (f"package:demo,path:{saved_test},test_type:singular",)
            if command == "build-test":
                expected += (f"package:demo,path:{_MODEL},resource_type:model", "package:other,file:base.sql,resource_type:model")
            assert args[args.index("--select") + 1:] == expected
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    asyncio.run(run.execute())
    assert calls == (["parse", "build"] if command == "build-test" else ["test"])


@pytest.mark.parametrize("command", ["build-test", "test-file"])
@pytest.mark.parametrize("change", ["revision", "ignore"])
def test_saved_test_changes_refused_before_launch(project, saved_test, monkeypatch, command, change):
    run = runtime.prepare_dbt_run(str(project), saved_test, file_revision(_SQL), DbtTargetSettings(), command)
    if change == "revision":
        (project / saved_test).write_text("select 2")
    else:
        (project / ".dbtignore").write_text(saved_test + "\n")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **kw: pytest.fail("Launched dbt after test changed"))
    with pytest.raises(DbtError, match="changed on disk|indexed singular SQL test"):
        asyncio.run(run.execute())


@pytest.mark.parametrize("path", ["", "models/report.sql", "checks/generic/helper.sql", "checks/fixtures/data.sql",
                                  "checks/report[1].sql"])
def test_saved_test_refuses_nonliteral_or_unscoped_paths(project, saved_test, path):
    if path.startswith("checks/"):
        (project / path).parent.mkdir(exist_ok=True)
        (project / path).write_bytes(_SQL.encode())
    with pytest.raises(DbtError, match="singular SQL test|selected literally"):
        runtime.prepare_dbt_run(str(project), path, file_revision(_SQL), DbtTargetSettings(), "build-test")


@pytest.mark.parametrize("command", [*runtime.MODEL_RUN_SCOPES, "build", "compile", "test"])
def test_model_uses_exact_file_and_active_package(project, command):
    target = "models/demo.sql"  # Bare 'demo' also matches every model in this project.
    (project / target).write_bytes(_SQL.encode())
    run = runtime.prepare_dbt_run(str(project), target, file_revision(_SQL), DbtTargetSettings(), command)
    assert run.args[run.args.index("--select") + 1:] == ("package:demo,path:models/demo.sql",)
    assert run.model_scope == (command if command in runtime.MODEL_RUN_SCOPES else "run")


def test_versioned_model_selects_defined_file_and_version(project):
    (project / "models/schema.yml").write_text(
        "version: 2\nmodels:\n- name: revenue\n  versions:\n  - v: 1\n    defined_in: report\n  - v: 2\n",
        encoding="utf-8")
    run = _plan(project, "run")
    assert run.selector == "package:demo,path:models/report.sql,fqn:revenue.v1"


@pytest.mark.parametrize("folder", ["one two", "one,two", "one[two]"])
def test_model_refuses_selector_syntax_in_file_path(project, folder):
    path = f"models/{folder}/metric.sql"
    (project / path).parent.mkdir()
    (project / path).write_bytes(_SQL.encode())
    with pytest.raises(DbtError, match="selected literally"):
        runtime.prepare_dbt_run(str(project), path, file_revision(_SQL), DbtTargetSettings(), "run")


@pytest.mark.parametrize("command,parents,children", [("run-with-deps", True, False),
                                                      ("run-with-descendants", False, True),
                                                      ("run-with-both", True, True)])
def test_graph_selection_follows_only_exact_models_relatives(project, monkeypatch, command, parents, children):
    run = _plan(project, command)
    root, foreign = "model.demo.report", "model.other.report"
    base, unused = "model.other.base", "model.demo.unused"
    child = "model.demo.detail"
    calls = []

    async def execute(plan, args, events):
        calls.append(plan.verb)
        if plan.verb == "parse":
            assert "--select" not in args and "--no-partial-parse" in args
            assert plan.artifact_dir != run.artifact_dir
            plan.artifact_dir.mkdir()
            nodes = {key: {"package_name": key.split(".")[1], "resource_type": "model", "original_file_path": path}
                     for key, path in ((root, _MODEL), (foreign, _MODEL), (base, "models/base.sql"),
                                       (unused, "models/unused.sql"), (child, "models/detail.sql"))}
            manifest = {"metadata": {"invocation_id": _CURRENT, "dbt_schema_version": _MANIFEST_SCHEMA,
                                     "project_name": "demo"}, "nodes": nodes,
                        "parent_map": {root: [base], foreign: [unused], unused: [base], base: [], child: [root]},
                        "child_map": {root: [child], foreign: [], unused: [foreign], base: [root, unused], child: []}}
            (plan.artifact_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            _event(events, "MainReportVersion", "A001")
        else:
            expected = [f"package:demo,path:{_MODEL}"]
            if parents:
                expected.append("package:other,file:base.sql")
            if children:
                expected.append("package:demo,path:models/detail.sql")
            assert args[args.index("--select") + 1:] == tuple(expected)
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    asyncio.run(run.execute())
    assert calls == ["parse", "run"]


def test_upstream_parse_cannot_retarget_the_following_write(project, monkeypatch):
    run = _plan(project, "run-with-deps")
    execute = runtime._execute

    async def parse_then_launch(plan, args, events):
        if plan.verb != "parse":
            return await execute(plan, args, events)
        plan.artifact_dir.mkdir()
        manifest = {"metadata": {"invocation_id": _CURRENT, "dbt_schema_version": _MANIFEST_SCHEMA, "project_name": "demo"},
                    "nodes": {"model.demo.report": {"package_name": "demo", "resource_type": "model", "original_file_path": _MODEL}},
                    "parent_map": {"model.demo.report": []}}
        (plan.artifact_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        _event(events, "MainReportVersion", "A001")
        with (project / "profiles.yml").open("a", encoding="utf-8") as profile:
            profile.write("      schema: another_destination\n")
        return 0

    monkeypatch.setattr(runtime, "_execute", parse_then_launch)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **kw: pytest.fail("Launched dbt after its target changed"))
    with pytest.raises(DbtError, match="profile changed before launch"):
        asyncio.run(run.execute())


def test_lost_nested_project_does_not_fall_back_to_parent(project):
    nested = project / "nested"
    nested.mkdir()
    config = nested / "dbt_project.yml"
    config.write_text("name: inner\n", encoding="utf-8")
    debug = runtime.prepare_dbt_run(str(nested), "", "", DbtTargetSettings(), "debug")
    config.unlink()
    assert runtime.discover_dbt_project(nested) == project  # Explicit CLI discovery still walks up.
    with pytest.raises(DbtError, match="dbt_project.yml"):
        runtime.prepare_dbt_run(str(nested), "", "", DbtTargetSettings(), "debug")
    with pytest.raises(DbtError, match="dbt_project.yml"):
        runtime.dbt_named_selectors(DbtFiles(nested))
    with pytest.raises(DbtError, match="dbt_project.yml"):
        asyncio.run(debug.execute())


@pytest.mark.parametrize("workspace_override", [False, True])
def test_debug_uses_effective_directory_for_templated_profile(project, monkeypatch, workspace_override):
    (project / "dbt_project.yml").write_text("name: demo\nprofile: \"{{ env_var('DBT_PROFILE') }}\"\n", encoding="utf-8")
    monkeypatch.setenv("DBT_PROFILES_DIR", "shell-dir")
    path = "workspace-dir/profiles.yml" if workspace_override else ""
    run = runtime.prepare_dbt_run(str(project), "", "", DbtTargetSettings(path), "debug")
    expected = project / ("workspace-dir" if workspace_override else "shell-dir")
    assert run.args[run.args.index("--profiles-dir") + 1] == str(expected)
    assert "--profile" not in run.args


def test_named_selector_and_state_are_separate_argv(project):
    (project / "selectors.yml").write_text("selectors:\n- name: daily\n  definition: tag:daily\n", encoding="utf-8")
    state = project / "state snapshot"
    state.mkdir()
    with pytest.raises(DbtError, match="manifest.json"):
        _plan(project, "build", model=False, named_selector="daily", state_path=state.name, defer=True)
    (state / "manifest.json").write_text(json.dumps({"metadata": {"dbt_schema_version": _MANIFEST_SCHEMA}, "nodes": {}}),
                                        encoding="utf-8")
    run = _plan(project, "build", model=False, named_selector="daily", state_path=state.name, defer=True)
    assert run.root == project
    assert run.args[run.args.index("--selector") + 1] == "daily"
    assert run.args[run.args.index("--state") + 1] == str(state)
    assert run.args[run.args.index("--defer-state") + 1] == str(state)
    assert "--select" not in run.args
    assert "--defer" in run.args
    run.artifact_dir.mkdir(parents=True)
    with pytest.raises(DbtError, match="different directories"):
        _plan(project, "build", model=False, named_selector="daily", state_path=str(run.artifact_dir), defer=True)


@pytest.mark.parametrize("change", ["definition", "addition", "move", "package"])
def test_reviewed_selection_rejects_changed_saved_inputs_even_for_cached_launch(project, monkeypatch, change):
    selectors = project / "selectors.yml"
    selectors.write_text("selectors: [{name: daily, definition: 'tag:daily'}]\n", encoding="utf-8")

    def prepare():
        return _plan(project, "build", model=False, named_selector="daily").with_review_inputs()

    reviewed = prepare()
    assert reviewed == prepare()
    if change == "definition":
        before = selectors.stat()
        selectors.write_text("selectors: [{name: daily, definition: 'tag:other'}]\n", encoding="utf-8")
        os.utime(selectors, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif change == "addition":
        (project / "models/added.sql").write_text("{{ config(tags=['daily']) }} select 2")
    elif change == "move":
        (project / _MODEL).rename(project / "models/moved.sql")
    else:
        package = project / "dbt_packages/other/macros"
        package.mkdir(parents=True)
        (package / "generate.sql").write_text("{% macro generate() %}select 1{% endmacro %}")
    current = prepare()
    assert reviewed.args == current.args and reviewed != current
    monkeypatch.setattr(runtime, "_execute", lambda *_: pytest.fail("dispatched a stale selection"))
    with pytest.raises(DbtError, match="changed"):
        asyncio.run(reviewed.execute())


def test_lineage_named_selection_rejects_changes_during_resolution_and_before_launch(project, monkeypatch):
    selectors = project / "selectors.yml"
    selectors.write_text("selectors: [{name: daily, definition: 'tag:daily'}]\n")
    graph = LineageGraph(DbtIndex(DbtFiles(project), {}), {})
    spec = GraphSelectionSpec(named_selector="daily")

    def resolve():
        return asyncio.run(resolve_execution_scope_via_dbt_ls(str(project), DbtTargetSettings(), spec, graph, verb="run"))

    async def execute(run, args, events):
        assert events.verb == "list"
        _event(events, "MainReportVersion", "A001")
        _event(events, "PrintEvent", "Z052", msg=json.dumps({"unique_id": "model.demo.report"}))
        if change_during_list:
            selectors.write_text("selectors: [{name: daily, definition: 'tag:third'}]\n")
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    change_during_list = False
    scope, run = resolve()
    assert scope.selected_unique_ids == ("model.demo.report",)
    selectors.write_text("selectors: [{name: daily, definition: 'tag:other'}]\n")
    with pytest.raises(DbtError, match="changed"):
        asyncio.run(run.execute())
    change_during_list = True
    with pytest.raises(DbtError, match="changed"):
        resolve()


@pytest.mark.parametrize("verb", ["seed", "snapshot"])
@pytest.mark.parametrize("spec", [GraphSelectionSpec(include_changed=True), GraphSelectionSpec(include_failed=True),
                                  GraphSelectionSpec(selected_keys=("missing",))])
def test_empty_graph_filter_never_lists_every_resource(project, monkeypatch, verb, spec):
    graph = LineageGraph(DbtIndex(DbtFiles(project), {}), {})
    monkeypatch.setattr(runtime, "_execute", lambda *_: pytest.fail("unqualified dbt ls"))
    with pytest.raises(DbtError, match="Select at least one"):
        asyncio.run(resolve_execution_scope_via_dbt_ls(str(project), DbtTargetSettings(), spec, graph, verb=verb))


def test_reviewed_state_reaches_actual_child_process(project, monkeypatch):
    state = project / "reviewed"
    state.mkdir()
    (state / "manifest.json").write_text(json.dumps({"metadata": {"dbt_schema_version": _MANIFEST_SCHEMA}, "nodes": {}}))
    forbidden = [prefix + flag for flag in ("DEFER_STATE", "FAVOR_STATE_MODE", "STATE", "EXCLUDE")
                 for prefix in ("DBT_", "DBT_ENGINE_")]
    for key in forbidden:
        monkeypatch.setenv(key, "different")
    check = ("import os, sys; a=sys.argv; "
             f"assert not set({forbidden!r}).intersection(os.environ); "
             f"assert a[a.index('--state')+1] == a[a.index('--defer-state')+1] == {str(state)!r}; "
             "assert os.environ['PYTHON_DOTENV_DISABLED'] == '1'")
    run = replace(_plan(project, "build", model=False, select="tag:daily", state_path=str(state), defer=True),
                  runtime=runtime.DbtRuntime("child", (sys.executable, "-I", "-c", check)))
    assert asyncio.run(runtime._execute(run, run.args, runtime._Events("build", 10, None))) == 0
    (state / "manifest.json").write_text("{}")
    with pytest.raises(DbtError, match="changed"):
        asyncio.run(runtime._execute(run, run.args, runtime._Events("build", 10, None)))


@pytest.mark.parametrize("live", [False, pytest.param(True, marks=pytest.mark.postgres)])
def test_freshness_preview_uses_same_sources_as_reviewed_test(project, monkeypatch, live):
    from datapug_dbt.dbt_setup import _profile

    route = {"HOST": "127.0.0.1", "PORT": "9", "DATABASE": "offline", "USER": "analyst", "SCHEMA": "public",
             "SSLMODE": "prefer"}
    if live:
        import psycopg
        if not (dsn := os.environ.get("DATAPUG_TEST_POSTGRES_DSN")):
            pytest.skip("Set DATAPUG_TEST_POSTGRES_DSN to execute the reviewed freshness selection")
        params = psycopg.conninfo.conninfo_to_dict(dsn)
        with psycopg.connect(dsn, connect_timeout=5) as con:
            route.update(HOST=con.info.host, PORT=str(con.info.port), DATABASE=con.info.dbname, USER=con.info.user,
                         SCHEMA=con.execute("select current_schema()").fetchone()[0], SSLMODE=params.get("sslmode", "prefer"))
        password = params.get("password", os.environ.get("PGPASSWORD", ""))
    else:
        password = "offline"
    for key, value in route.items():
        monkeypatch.setenv("DBT_PG_" + key, value)
    monkeypatch.setenv("DBT_ENV_SECRET_PG_PASSWORD", password)
    (project / "profiles.yml").write_text(_profile("postgres", "demo"))
    (project / "dbt_project.yml").write_text("name: demo\nprofile: demo\nversion: '1.0'\nconfig-version: 2\n")
    (project / "models/sources.yml").write_text(
        "version: 2\nsources:\n- name: raw\n  tables:\n  - name: changed\n  - name: unchanged\n")
    (project / "tests").mkdir()
    for name in ("changed", "unchanged"):
        (project / "tests" / (name + "_check.sql")).write_text(
            f"-- depends_on: {{{{ source('raw', '{name}') }}}}\nselect 1 where false\n")
    state = project / "baseline"
    target = project / "target" / "dev"
    files = []
    for current, directory in ((False, state), (True, target)):
        directory.mkdir(parents=True)
        rows = []
        for name in ("changed", "unchanged"):
            time = "2026-01-02T00:00:00Z" if current and name == "changed" else "2026-01-01T00:00:00Z"
            rows.append({"unique_id": "source.demo.raw." + name, "max_loaded_at": time, "snapshotted_at": time,
                         "max_loaded_at_time_ago_in_s": 0, "status": "pass", "criteria": {}, "adapter_response": {},
                         "timing": [], "thread_id": "Thread-1", "execution_time": 0})
        artifact = {"metadata": {"dbt_schema_version": "https://schemas.getdbt.com/dbt/sources/v3.json"},
                    "results": rows, "elapsed_time": 0}
        path = directory / "sources.json"
        content = json.dumps(artifact).encode()
        path.write_bytes(content)
        files.append((path, content))
    run = _plan(project, "test", model=False, select="source_status:fresher+", state_path=state.name)
    ids, total = asyncio.run(run.list_nodes())
    assert total == 1 and ids == ("test.demo.changed_check",)
    assert set(target.iterdir()) == {target / "sources.json"} and not run.log_dir.exists()
    if live:
        result = asyncio.run(run.execute())
        assert result.exit_code == 0, result.message
        assert tuple(node.unique_id for node in result.nodes) == ids
        assert result.invocation_id and result.nodes[0].status == "pass" and result.nodes[0].test_revision
    assert all(path.read_bytes() == content for path, content in files)
    (target / "sources.json").write_bytes(b"{}")
    with pytest.raises(DbtError, match="changed"):
        asyncio.run(run.execute())


@pytest.mark.parametrize("case", ["untouched", "same-invocation-spoof", "stale-source", "valid"])
def test_compile_only_returns_current_artifacts(project, monkeypatch, case):
    run = _plan(project, "compile")
    _artifacts(run, invocation=_CURRENT if case == "same-invocation-spoof" else _OLD)

    async def execute(plan, args, events):
        _event(events, "MainReportVersion", "A001")
        if case in {"stale-source", "valid"}:
            _artifacts(plan, raw="select 9" if case == "stale-source" else _SQL.strip())
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    result = asyncio.run(run.execute())
    if case != "valid":
        assert not result.compiled_sql
        assert not result.artifact_revision
    else:
        assert result.compiled_sql == "select 1 as compiled"
        assert runtime.dbt_artifact_revision(run) == result.artifact_revision
        assert runtime.dbt_artifact_current(run, result.artifact_revision)
        (project / "profiles.yml").unlink()
        assert not runtime.dbt_artifact_current(run, result.artifact_revision)
        assert runtime.dbt_artifact_revision(run) == ()


@pytest.mark.parametrize("case", ["unchanged", "wrong-target", "failed"])
def test_project_compile_never_reports_unverified_artifacts(project, monkeypatch, case):
    run = _plan(project, "compile-project", model=False)
    _artifacts(run, invocation=_OLD)

    async def execute(plan, args, events):
        assert "--select" not in args and "--selector" not in args and "--write-json" in args
        _event(events, "MainReportVersion", "A001")
        if case != "unchanged":
            _artifacts(plan)
        if case == "wrong-target":
            file = plan.artifact_dir / "run_results.json"
            results = json.loads(file.read_bytes())
            results["args"]["target"] = "elsewhere"
            file.write_text(json.dumps(results), encoding="utf-8")
        return int(case == "failed")

    monkeypatch.setattr(runtime, "_execute", execute)
    result = asyncio.run(run.execute())
    assert not result.artifact_revision and not result.nodes and not result.compiled_sql


def test_build_failure_links_to_the_yaml_test_without_echoing_error(project, monkeypatch):
    properties = "models/schema.yml"
    (project / properties).write_text("models:\n- name: report\n  columns:\n  - name: id\n    data_tests:\n    - not_null\n",
                                      encoding="utf-8")
    run = _plan(project, "build")

    async def execute(plan, args, events):
        _event(events, "MainReportVersion", "A001")
        node = {"unique_id": "test.demo.not_null_report_id.b12d", "resource_type": "test", "package_name": "demo",
                "original_file_path": properties, "attached_node": "model.demo.report", "column_name": "id",
                "test_metadata": {"name": "not_null"}}
        _artifacts(plan, extra=[(node, {"status": "fail", "failures": 3, "message": "password=some-secret"})])
        return 1

    monkeypatch.setattr(runtime, "_execute", execute)
    result = asyncio.run(run.execute())
    assert [(row.path, row.row) for row in result.nodes] == [(_MODEL, None), (properties, 5)]
    assert "3 failures reported" in result.nodes[-1].reason
    assert result.exit_code == 1 and not result.message  # No separate target error for a verified test failure.
    assert result.invocation_id == _CURRENT and not result.nodes[0].test_revision and len(result.nodes[1].test_revision) == 64
    assert [n.source_revision for n in result.nodes] == [file_revision(_SQL), DbtFiles(project).read(properties).revision]
    assert result.nodes[1].source_revision != result.nodes[1].test_revision
    assert "some-secret" not in repr(result)


@pytest.mark.parametrize("response,seconds,expected", [
    ({"rows_affected": 0}, 0, (0, 0.0)), ({"rows_affected": 2310}, 0.125, (2310, 0.125)),
    ({"rows_affected": -1}, 2.5, (None, 2.5)), ({}, None, (None, None)),
    ("private adapter response", 0.125, (None, 0.125)), ({"rows_affected": 4}, -1, (4, None)),
    ({"rows_affected": True}, False, (None, None)), ({"rows_affected": 1.5}, "private", (None, None)),
    ({"rows_affected": 2**63}, 1e300, (None, None)),
])
def test_build_metrics_preserve_zero_and_ignore_unreported_or_invalid_values(project, monkeypatch, response, seconds, expected):
    async def execute(plan, args, events):
        _event(events, "MainReportVersion", "A001")
        _artifacts(plan, model_result={"adapter_response": response, "execution_time": seconds, "failures": 3})
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    node, = asyncio.run(_plan(project, "build").execute()).nodes
    assert node.status == "success" and (node.rows_affected, node.execution_time) == expected
    assert "private" not in repr(node)


def test_results_and_failure_evidence_share_one_source_snapshot(project, monkeypatch):
    files = DbtFiles(project)
    path = "models/check.sql"
    text = "select 1 where false\n"
    (project / path).write_bytes(text.encode())
    original_read = files.read

    def read_then_edit(filename):
        doc = original_read(filename)
        (project / filename).write_bytes(b"select 'changed'\n")
        return doc

    monkeypatch.setattr(files, "read", read_then_edit)
    nodes, rows = {}, {}
    for uid in ("test.demo.first", "test.demo.second"):
        nodes[uid] = dict(unique_id=uid, resource_type="test", package_name="demo", original_file_path=path,
                          raw_code=text.strip(), compiled=True, compiled_code=text)
        rows[uid] = dict(status="fail", compiled=True, compiled_code=text)
    manifest = {"nodes": nodes, "metadata": {"invocation_id": _CURRENT}}
    results = runtime._report(files, manifest, rows, stamps=("manifest", "results"))
    assert [(n.source_revision, n.evidence.revision, n.evidence.sql) for n in results] == [
        (file_revision(text), file_revision(text), text)] * 2


def test_native_live_events_are_scoped_redacted_and_monotonic(project, monkeypatch):
    run = _plan(project, "build")
    updates, messages = [], []
    model, passed, failed, skipped = "model.demo.report", "test.demo.ok.abc", "test.demo.bad.123", "model.demo.child"

    async def execute(plan, args, events):
        def node(uid, status="started"):
            return dict(unique_id=uid, resource_type=uid.split(".")[0], node_status=status, node_path="some-secret.sql")

        def begin(uid, **extra):
            _event(events, "LogStartLine", "Q011", node_info=node(uid), description="some-secret", index=1, total=4, **extra)

        begin(model)  # Not attributed until Core identifies the invocation.
        _event(events, "MainReportVersion", "A001")
        begin("model.demo.unrelated", invocation=_OLD)
        begin("model.demo.bad\nidentifier")
        begin("model..report")
        _event(events, "LogStartLine", "Q007", node_info=node(passed))
        _event(events, "LogTestResult", "Q007", status=["pass"], node_info=node(passed))
        begin(model)
        _event(events, "NodeStart", "Q024", node_info=node(model))
        _event(events, "LogModelResult", "Q012", status="CREATE VIEW", node_info=node(model, "success"), execution_time=0.25)
        for invocation, count in ((_OLD, 59), (_CURRENT, 0), (_CURRENT, 0)):
            _event(events, "NodeFinished", "Q025", invocation=invocation, node_info=node(model),
                   run_result={"status": "success", "adapter_response": {"rows_affected": count, "_message": "some-secret"}})
        begin(model)  # A late start cannot reopen a finished node.
        _event(events, "LogTestResult", "Q007", status="pass", node_info=node(passed, "pass"))
        _event(events, "NodeFinished", "Q025", run_result={"status": "pass", "message": "some-secret"}, node_info=node(passed))
        begin(failed)
        _event(events, "LogTestResult", "Q007", status="fail", node_info=node(failed, "fail"), num_failures=1)
        _event(events, "SkippingDetails", "Q034", node_info=node(skipped, "skipped"))
        _event(events, "StatsLine", "Z023")
        return 1

    monkeypatch.setattr(runtime, "_execute", execute)
    result = asyncio.run(run.execute(messages.append, node_progress=updates.append))
    assert updates == [runtime.DbtNodeUpdate(model, "running"), runtime.DbtNodeUpdate(model, "success", execution_time=0.25),
                       runtime.DbtNodeUpdate(model, "success", 0, 0.25), runtime.DbtNodeUpdate(passed, "pass"),
                       runtime.DbtNodeUpdate(failed, "running"), runtime.DbtNodeUpdate(failed, "fail"),
                       runtime.DbtNodeUpdate(skipped, "skipped")]
    assert messages == ["dbt Core started.", "dbt finished processing the selection."]
    assert not result.nodes  # Streaming events do not substitute for verified artifacts.


def test_live_event_bound_preserves_tracked_terminal_updates(monkeypatch):
    monkeypatch.setattr(runtime, "_LIVE_NODE_LIMIT", 1)
    updates = []
    events = runtime._Events("test", 10, None, node_progress=updates.append)
    _event(events, "MainReportVersion", "A001")
    first, second = {"unique_id": "test.demo.first"}, {"unique_id": "test.demo.second"}
    _event(events, "NodeStart", "Q024", node_info=first)
    _event(events, "LogTestResult", "Q007", status="error", node_info=second)
    _event(events, "NodeFinished", "Q025", node_info=first, run_result={"status": "warn"})
    assert updates == [runtime.DbtNodeUpdate("test.demo.first", state) for state in ("running", "warn")]


def test_preview_is_literal_and_empty_rows_are_a_verified_result(project, monkeypatch):
    sql = "SELECT '{{ password }}', '{% endraw %}', '💡', '\\x27' -- comment\r\n"
    run = _plan(project, "show", model=False, preview_sql=sql)
    progress = []

    async def execute(plan, args, events):
        template = args[args.index("--inline") + 1]
        rendered = Environment().from_string(template).render(password="wrong")
        with closing(sqlite3.connect(':memory:')) as db:
            assert db.execute(rendered).fetchone() == ('{{ password }}', '{% endraw %}', '💡', '\\x27')
        assert Path(args[args.index("--target-path") + 1]) != run.artifact_dir
        assert Path(args[args.index("--log-path") + 1]) != run.log_dir
        assert "--no-write-json" in args
        _event(events, "MainReportVersion", "A001")
        _event(events, "LogStartLine", "Q011", description="some-secret", index="spoofed", total=99)
        _event(events, "ShowNode", "Q041", invocation=_OLD, is_inline=True, node_name="inline_query",
               output_format="json", preview='[{"key":"some-secret"}]')
        _event(events, "ShowNode", "Q041", is_inline=True, node_name="inline_query", output_format="json", preview="[]")
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    result = asyncio.run(run.execute(progress.append))
    assert result.preview_available and result.preview == ()
    assert progress == ["dbt Core started."]
    assert "some-secret" not in repr(result)


@pytest.mark.parametrize('command', ['show', 'show-query', 'show-test'])
@pytest.mark.parametrize('query,expected', [
    ('select a.id, sum(b.qty) as total from {items} a join {payments} b on a.id=b.id '
     'group by a.id having sum(b.qty)>0 order by total desc limit 10; -- final comment', [(2, 9), (3, 7)]),
    ('with totals as (select id, sum(qty) as total from {payments} group by id) '
     'select * from totals order by total desc limit 1 offset 1; -- final comment', [(3, 7)]),
    ('select id from {items} union all select id from {items} order by id limit 3 offset 1', [(1,), (2,)]),
    ("select '; -- {{ untouched }}' as note from {items} limit 0;", []),
])
def test_show_caps_outer_query_without_changing_authored_limits(project, saved_test, command, query, expected):
    from dbt.include import global_project

    # Exercise Core's real default limiter, also used unchanged by dbt-sqlite.
    macro = Path(global_project.__file__).parent / 'macros/adapters/show.sql'
    limiter = Environment().from_string(macro.read_text()).module.default__get_limit_sql
    authored = query.replace('{items}', "{{ source('raw', 'items') }}").replace(
        '{payments}', "{{ source('raw', 'payments') }}")
    compiled = query.replace('{items}', 'items').replace('{payments}', 'payments')
    run = runtime.prepare_dbt_run(str(project), saved_test if command == 'show-test' else '', '',
                                  DbtTargetSettings(), command, limit=2,
                                  preview_sql=compiled if command == 'show' else authored)
    inline = run.args[run.args.index('--inline') + 1]
    rendered = Environment().from_string(inline).render(
        execute=True, modules={'re': re}, builtins={'source': lambda source, table: table})
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('create table items (id integer)')
        db.executemany('insert into items values (?)', [(1,), (2,), (3,)])
        db.execute('create table payments (id integer, qty integer)')
        db.executemany('insert into payments values (?, ?)', [(1, 2), (1, 3), (2, 9), (3, 7)])
        assert db.execute(limiter(rendered, run.limit)).fetchall() == expected


@pytest.mark.parametrize('error,detail', [
    ('near "limit": syntax error', 'near LIMIT'),
    ('syntax error at or near "FROM"', 'near FROM'),
    ('near ";": syntax error', 'terminator'),
    ('near ")": syntax error', 'closing parenthesis'),
    ('incomplete input', 'Incomplete SQL'),
    ('near "private_column": syntax error', 'Check SQL syntax'),
    ('near "private-token-value": syntax error', 'Check SQL syntax'),
])
def test_show_syntax_diagnostics_expose_only_known_grammar_tokens(error, detail):
    from datapug_dbt.run_history import _classified

    events = runtime._Events('show', 2, None)
    _event(events, 'MainReportVersion', 'A001')
    _event(events, 'MainEncounteredError', 'Z002', exc=error + '\npassword=some-secret')
    result = runtime._show_result(1, events)
    assert not result.preview_available and detail in result.message
    assert 'private' not in result.message and 'some-secret' not in repr(result)
    assert all(_classified(reason, reason=True) for reason in events.issues)


def test_cancellation_during_spawn_still_reaps_the_child(project, monkeypatch):
    run = _plan(project, "debug", model=False)

    async def cancel():
        starting, release = asyncio.Event(), asyncio.Event()

        class Child:
            stdout = asyncio.StreamReader()
            returncode = None
            killed = False
            reaped = False

            def kill(self):
                self.killed = True
                self.stdout.feed_eof()

            async def wait(self):
                self.reaped = True
                return -1

        child = Child()

        async def spawn(*argv, **kwargs):
            assert argv[-(len(run.runtime.argv) + len(run.args)):] == (*run.runtime.argv, *run.args)
            assert kwargs["cwd"] == project
            starting.set()
            await release.wait()
            return child

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(runtime, "_stop_process_tree", lambda process, job: process.kill())
        task = asyncio.create_task(runtime._execute(run, run.args, runtime._Events("debug", 50, None)))
        await starting.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert child.killed and child.reaped

    asyncio.run(cancel())


@pytest.mark.parametrize("exit_wrapper", [False, True])
def test_cancel_terminates_real_launcher_and_descendant_holding_stdout(project, exit_wrapper):
    # Each process keeps a separate control connection alive. Closing them in finally
    # releases the children even if a regression fails to terminate a process.
    connect = ("import socket,sys; "
               "s=socket.create_connection(('127.0.0.1', int(sys.argv[1]))); ")
    child = ("import sys; " + ("sys.stdin.buffer.read(1); " if exit_wrapper else "") + connect +
             "s.sendall(b'child\\n'); s.recv(1)")
    wrapper = (connect + "import subprocess; s.sendall(b'wrapper\\n'); "
               "p=subprocess.Popen([sys.executable, '-I', '-c', sys.argv[2], sys.argv[1]], stdin=subprocess.PIPE); "
               + ("sys.exit(0)" if exit_wrapper else "s.recv(1)"))

    async def cancel():
        ready = asyncio.Event()
        peers = {}

        async def connected(reader, writer):
            peers[await reader.readline()] = (reader, writer)
            if len(peers) == 2:
                ready.set()

        async with await asyncio.start_server(connected, "127.0.0.1", 0) as server:
            port = str(server.sockets[0].getsockname()[1])
            run = replace(_plan(project, "debug", model=False), runtime=runtime.DbtRuntime(
                "launcher", (sys.executable, "-I", "-c", wrapper, port, child)))
            task = asyncio.create_task(runtime._execute(run, (), runtime._Events("debug", 50, None)))
            try:
                await asyncio.wait_for(ready.wait(), 10)
                assert set(peers) == {b"wrapper\n", b"child\n"}
                task.cancel()
                done, _ = await asyncio.wait((task,), timeout=5)
                assert task in done, "dbt cancellation hung while a descendant held stdout"
                with pytest.raises(asyncio.CancelledError):
                    await task
                for reader, _ in peers.values():
                    try:
                        assert await asyncio.wait_for(reader.read(1), 3) == b""
                    except ConnectionResetError:
                        pass  # Windows can reset the socket when its process is killed.
            finally:
                for _, writer in peers.values():
                    writer.close()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(cancel())


def test_event_stream_discards_oversized_and_incomplete_lines(monkeypatch):
    monkeypatch.setattr(runtime, "_EVENT_LIMIT", 8)

    async def lines():
        stream = asyncio.StreamReader()
        stream.feed_data(b"too-long-line\nvalid\npartial")
        stream.feed_eof()
        return [line async for line in runtime._lines(stream)]

    assert asyncio.run(lines()) == [b"valid"]


@pytest.mark.parametrize("value", ["tag:orders --full-refresh", "-s", "tag:orders\n--debug", "x;echo", "a" * 513,
                                   " ".join(["tag:x"] * 65)])
@pytest.mark.parametrize("option", ["select", "exclude"])
def test_adhoc_selection_refuses_options_and_unbounded_tokens(project, value, option):
    with pytest.raises(DbtError, match="selection tokens"):
        _plan(project, "build", model=False, **{option: value})


def test_adhoc_preview_preserves_state_and_redacts_cli(project, monkeypatch):
    directory = project / "it's a state dir"
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps({"metadata": {"dbt_schema_version": _MANIFEST_SCHEMA}, "nodes": {}}))
    plan = _plan(project, "build", model=False, select="state:modified+ +tag:daily", exclude="tag:slow tag:skip",
                 state_path=directory.name, defer=True, vars_override="{token: private-value}")

    async def execute(actual, args, events):
        assert actual is plan and "list" in args and "build" not in args and "--defer" in args
        for flag in ("--profile", "--target", "--profiles-dir", "--state", "--defer-state", "--vars", "--project-dir"):
            assert args[args.index(flag) + 1] == plan.args[plan.args.index(flag) + 1]
        assert args[args.index("--select") + 1:args.index("--exclude")] == ("state:modified+", "+tag:daily")
        assert args[args.index("--exclude") + 1:args.index("--output")] == ("tag:slow", "tag:skip")
        assert args[args.index("--target-path") + 1] != str(plan.artifact_dir)
        _event(events, "MainReportVersion", "A001")
        _event(events, "PrintEvent", "Z052", msg=json.dumps({"unique_id": "model.demo.wrong"}), invocation=_OLD)
        _event(events, "PrintEvent", "Z052", msg=json.dumps({"unique_id": "model.demo.report"}))
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    assert asyncio.run(plan.list_nodes()) == (("model.demo.report",), 1)
    command = plan.selection_command()
    assert "build" in command and "state:modified+" in command and "tag:slow" in command
    assert "private-value" not in repr(plan) and "private-value" not in command and "--vars" not in command
    if os.name == "nt":
        assert command.startswith("& '") and "it''s a state dir" in command
    else:
        import shlex
        assert shlex.split(command) == [*plan.runtime.argv, *replace(plan, vars_override="").args]
    with pytest.raises(DbtError, match="either a named"):
        _plan(project, "build", model=False, named_selector="daily", exclude="tag:slow")


def test_selection_preview_is_bounded_and_oversized_scope_is_refused(project, monkeypatch):
    ids = tuple(f"model.demo.m{i}" for i in range(501))
    plan = _plan(project, "run", model=False, select="tag:daily").with_review_inputs()

    async def execute(run, args, events):
        _event(events, "MainReportVersion", "A001")
        for uid in ids:
            _event(events, "PrintEvent", "Z052", msg=json.dumps({"unique_id": uid}))
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    assert asyncio.run(plan.list_nodes()) == (ids[:500], 501)
    assert asyncio.run(plan.list_nodes(complete=True)) == (ids, 501)
    monkeypatch.setattr(runtime, "_LIST_LIMIT", 500)
    for complete in (False, True):
        with pytest.raises(DbtError, match="review limit"):
            asyncio.run(plan.list_nodes(complete=complete))


def test_adhoc_real_dbt_list_without_warehouse(project):
    (project / "dbt_project.yml").write_text("name: demo\nprofile: demo\nversion: '1.0.0'\nconfig-version: 2\n")
    (project / "profiles.yml").write_text(
        "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, host: 127.0.0.1, port: 9, user: dev, "
        "password: local, dbname: offline, schema: analytics, threads: 1}\n")
    (project / _MODEL).write_text("{{ config(tags=['daily']) }} select 1 as id")
    (project / "models/slow.sql").write_text("{{ config(tags=['daily', 'slow']) }} select 2 as id")
    plan = _plan(project, "run", model=False, select="tag:daily", exclude="tag:slow")
    assert asyncio.run(plan.list_nodes()) == (("model.demo.report",), 1)
    assert not plan.artifact_dir.exists() and not plan.log_dir.exists()


def test_uv_run_model_without_dbt_on_path(project, monkeypatch):
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is not installed")
    # Simulate a uv tool installation with an unrelated ambient VIRTUAL_ENV.
    # The disabled node exercises real `uv run dbt` and its CLI arguments without a database.
    monkeypatch.setenv("VIRTUAL_ENV", str(project / "ambient-unrelated-venv"))
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.setenv("PATH", str(Path(uv).parent))
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_WORKING_DIR", str(project.parent))
    monkeypatch.setenv("UV_ENV_FILE", str(project / "missing.env"))
    (project / "profiles.yml").write_text(
        "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, host: 127.0.0.1, port: 9, user: dev, "
        "password: local, dbname: offline, schema: analytics, threads: 1}\n")
    sql = "{{ config(enabled=false) }} select 1 as id"
    (project / _MODEL).write_text(sql)
    plan = runtime.prepare_dbt_run(
        str(project), _MODEL, file_revision(sql), DbtTargetSettings(str(project)), "run",
        runtime_path=runtime.UV_RUN_DBT_RUNTIME,
    )
    assert Path(plan.runtime.argv[0]) == Path(uv) and plan.runtime.argv[1:] == ("run", "dbt")
    result = asyncio.run(plan.execute())
    assert result.exit_code == 0, result.message
    artifact = json.loads((plan.artifact_dir / "run_results.json").read_text(encoding="utf-8"))
    assert artifact["args"]["which"] == "run"
    assert artifact["args"]["select"] == ["package:demo,path:models/report.sql"]
    assert artifact["args"]["target"] == "dev"


def test_model_graph_both_real_dbt_parse_and_list_without_warehouse(project, monkeypatch):
    (project / "dbt_project.yml").write_text("name: demo\nprofile: demo\nversion: '1.0.0'\nconfig-version: 2\n")
    (project / "profiles.yml").write_text(
        "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, host: 127.0.0.1, port: 9, user: dev, "
        "password: local, dbname: offline, schema: analytics, threads: 1}\n")
    for name, dependency in (("base", ""), ("report", "base"), ("child", "report"), ("sibling", "base")):
        (project / "models" / f"{name}.sql").write_text(
            "select 1 as x" if not dependency else f"select * from {{{{ ref('{dependency}') }}}}")
    text = (project / _MODEL).read_text()
    plan = runtime.prepare_dbt_run(str(project), _MODEL, file_revision(text), DbtTargetSettings(), "run-with-both")
    execute = runtime._execute
    listed = []

    async def list_instead_of_materializing(run, args, events):
        if "run" not in args:
            assert "parse" in args or "list" in args
            return await execute(run, args, events)
        selectors = args[args.index("--select") + 1:]
        preview = replace(run, model_scope="run", selector=" ".join(selectors))
        nodes, total = await preview.list_nodes()
        assert total == len(nodes)
        listed.extend(nodes)
        return 0

    monkeypatch.setattr(runtime, "_execute", list_instead_of_materializing)
    asyncio.run(plan.execute())
    assert set(listed) == {"model.demo.base", "model.demo.report", "model.demo.child"}
    assert not plan.artifact_dir.exists() and not plan.log_dir.exists()


@pytest.mark.parametrize("command,artifact", [("build", "run_results.json"), ("compile-project", "manifest.json"),
                                               ("compile", "manifest.json")])
def test_oversized_verified_artifact_not_read(project, monkeypatch, command, artifact):
    plan = _plan(project, command, model=command != "compile-project")
    original_open = Path.open
    oversized = plan.artifact_dir / artifact

    async def execute(actual, args, events):
        _artifacts(actual)
        with oversized.open("wb") as handle:
            handle.truncate(runtime._MAX_ARTIFACT + 1)
        _event(events, "MainReportVersion", "A001")

        def guarded_open(path, *args, **kwargs):
            assert path != oversized, "must reject by stat, not load an oversized file"
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", guarded_open)
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    result = asyncio.run(plan.execute())
    assert artifact in result.message and "32 MiB" in result.message and "again" not in result.message
    assert not result.artifact_revision and not result.nodes and not result.compiled_sql


@pytest.mark.parametrize("directory", [".", "models", "../outside", ".git", "{{ env_var('WHERE') }}"])
def test_deps_refuses_unsafe_install_directory(project, directory):
    (project / "dbt_project.yml").write_text("name: demo\npackages-install-path: " + json.dumps(directory))
    with pytest.raises(DbtError):
        _plan(project, "deps", model=False)


def test_deps_installs_local_package_without_profile(project, monkeypatch):
    (project / "profiles.yml").unlink()
    (project / "dbt_project.yml").write_text("name: demo\nversion: '1.0.0'\nconfig-version: 2\n")
    (project / "packages.yml").write_text("packages:\n  - local: vendor/local_demo\n")
    vendor = project / "vendor/local_demo"
    vendor.mkdir(parents=True)
    (vendor / "dbt_project.yml").write_text("name: local_demo\nversion: '1.0.0'\nconfig-version: 2\n")
    monkeypatch.setenv("DBT_DOWNLOADS_DIR", str(project.parent / "unreviewed"))
    plan = _plan(project, "deps", model=False)
    assert not plan.target and "--target" not in plan.args and "--profiles-dir" not in plan.args
    assert "DBT_DOWNLOADS_DIR" not in plan._env() and not plan.artifact_dir.exists()
    result = asyncio.run(plan.execute())
    assert result.exit_code == 0, result.message
    assert (plan.artifact_dir / "local_demo/dbt_project.yml").is_file() and (project / "package-lock.yml").is_file()


def test_deps_refuses_hardlinked_lockfile(project):
    outside = project.parent / "outside.yml"
    outside.write_text("untouched")
    (project / "package-lock.yml").hardlink_to(outside)
    with pytest.raises(DbtError, match="not links"):
        _plan(project, "deps", model=False)
    assert outside.read_text() == "untouched"


@pytest.mark.parametrize("model_path_setting", ["./models", "Models"] if os.name == "nt" else ["./models"])
def test_model_graph_handles_dot_slash_and_windows_case_model_paths_real_dbt(project, monkeypatch, model_path_setting):
    (project / "dbt_project.yml").write_text(
        f"name: demo\nprofile: demo\nversion: '1.0.0'\nconfig-version: 2\nmodel-paths: ['{model_path_setting}']\n",
        encoding="utf-8",
    )
    (project / "profiles.yml").write_text(
        "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, host: 127.0.0.1, port: 9, user: dev, "
        "password: local, dbname: offline, schema: analytics, threads: 1}\n",
        encoding="utf-8",
    )
    (project / "models/staging").mkdir(parents=True)
    (project / "models/intermediate").mkdir(parents=True)
    (project / "models/marts").mkdir(parents=True)
    (project / "models/staging/stg_orders.sql").write_text("select 1 as id\n", encoding="utf-8")
    (project / "models/intermediate/int_billing__orders.sql").write_text(
        "select id from {{ ref('stg_orders') }}\n", encoding="utf-8"
    )
    (project / "models/marts/fct_orders.sql").write_text(
        "select id from {{ ref('int_billing__orders') }}\n", encoding="utf-8"
    )
    rel = "models/intermediate/int_billing__orders.sql"
    revision = DbtFiles(project).read(rel).revision
    plan = runtime.prepare_dbt_run(str(project), rel, revision, DbtTargetSettings(), "run-with-both")
    execute = runtime._execute
    listed: list[str] = []

    async def list_instead_of_materializing(run, args, events):
        if "run" not in args:
            return await execute(run, args, events)
        selectors = args[args.index("--select") + 1:]
        preview = replace(run, model_scope="run", selector=" ".join(selectors))
        nodes, total = await preview.list_nodes()
        assert total == len(nodes)
        listed.extend(nodes)
        return 0

    monkeypatch.setattr(runtime, "_execute", list_instead_of_materializing)
    asyncio.run(plan.execute())
    assert set(listed) == {
        "model.demo.stg_orders",
        "model.demo.int_billing__orders",
        "model.demo.fct_orders",
    }


def test_graph_selection_ignores_dangling_map_edges_and_falls_back_to_unique_package_fqn(project, monkeypatch):
    run = _plan(project, "run-with-both")
    root = "model.demo.report"
    pkg_a, pkg_b = "model.other.util_a", "model.other.util_b"
    dangling_parent = "source.demo.external.missing_from_map"
    dangling_child = "exposure.demo.missing_from_map"
    captured: list[tuple[str, ...]] = []

    async def execute(plan, args, events):
        if plan.verb == "parse":
            plan.artifact_dir.mkdir()
            nodes = {
                root: {
                    "package_name": "demo", "resource_type": "model",
                    "original_file_path": "./" + _MODEL, "fqn": ["demo", "report"],
                },
                pkg_a: {
                    "package_name": "other", "resource_type": "model",
                    "original_file_path": "models/a/util.sql", "fqn": ["other", "a", "util"],
                },
                pkg_b: {
                    "package_name": "other", "resource_type": "model",
                    "original_file_path": "models/b/util.sql", "fqn": ["other", "b", "util"],
                },
            }
            manifest = {
                "metadata": {"invocation_id": _CURRENT, "dbt_schema_version": _MANIFEST_SCHEMA, "project_name": "demo"},
                "nodes": nodes,
                "parent_map": {root: [pkg_a, dangling_parent], pkg_a: [], pkg_b: []},
                "child_map": {root: [dangling_child], pkg_a: [root], pkg_b: []},
            }
            (plan.artifact_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            _event(events, "MainReportVersion", "A001")
        else:
            captured.append(args[args.index("--select") + 1:])
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    asyncio.run(run.execute())
    assert captured == [(f"package:demo,path:{_MODEL}", "package:other,fqn:other.a.util,resource_type:model")]


def test_graph_selection_reports_specific_disabled_ignored_and_nonliteral_diagnostics(project, monkeypatch):
    # 1. Disabled model reports explicit disabled reason.
    run = _plan(project, "run-with-deps")

    async def parse_disabled(plan, args, events):
        assert plan.verb == "parse"
        plan.artifact_dir.mkdir()
        manifest = {
            "metadata": {"invocation_id": _CURRENT, "dbt_schema_version": _MANIFEST_SCHEMA, "project_name": "demo"},
            "nodes": {},
            "disabled": {
                "model.demo.report": [
                    {"package_name": "demo", "resource_type": "model", "original_file_path": _MODEL}
                ]
            },
            "parent_map": {},
        }
        (plan.artifact_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        _event(events, "MainReportVersion", "A001")
        return 0

    monkeypatch.setattr(runtime, "_execute", parse_disabled)
    with pytest.raises(DbtError, match=r"disabled.*enabled: false"):
        asyncio.run(run.execute())

    # 2. .dbtignore-excluded model reports explicit .dbtignore reason.
    (project / ".dbtignore").write_text(_MODEL + "\n", encoding="utf-8")

    async def parse_empty(plan, args, events):
        assert plan.verb == "parse"
        plan.artifact_dir.mkdir()
        manifest = {
            "metadata": {"invocation_id": _CURRENT, "dbt_schema_version": _MANIFEST_SCHEMA, "project_name": "demo"},
            "nodes": {},
            "parent_map": {},
        }
        (plan.artifact_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        _event(events, "MainReportVersion", "A001")
        return 0

    monkeypatch.setattr(runtime, "_execute", parse_empty)
    with pytest.raises(DbtError, match=r"excluded by \.dbtignore"):
        asyncio.run(run.execute())
    (project / ".dbtignore").unlink()

    # 3. Non-literal relative model path names the offending relative path.
    async def parse_bad_relative(plan, args, events):
        assert plan.verb == "parse"
        plan.artifact_dir.mkdir()
        bad_path = "models/my folder/upstream.sql"
        manifest = {
            "metadata": {"invocation_id": _CURRENT, "dbt_schema_version": _MANIFEST_SCHEMA, "project_name": "demo"},
            "nodes": {
                "model.demo.report": {
                    "package_name": "demo", "resource_type": "model",
                    "original_file_path": _MODEL, "fqn": ["demo", "report"],
                },
                "model.demo.upstream": {
                    "package_name": "demo", "resource_type": "model",
                    "original_file_path": bad_path, "fqn": ["demo", "my folder", "upstream"],
                },
            },
            "parent_map": {"model.demo.report": ["model.demo.upstream"], "model.demo.upstream": []},
        }
        (plan.artifact_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        _event(events, "MainReportVersion", "A001")
        return 0

    monkeypatch.setattr(runtime, "_execute", parse_bad_relative)
    with pytest.raises(DbtError, match=r"models/my folder/upstream\.sql"):
        asyncio.run(run.execute())
