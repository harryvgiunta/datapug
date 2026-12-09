import asyncio
import json
from types import SimpleNamespace
from uuid import UUID

import pytest

from datapug import dbt_run as runtime
from datapug.ai.dbt_workflow_run import validate_workflow
from datapug.dbt import DbtError
from datapug.dbt_files import DbtFiles
from datapug.dbt_profiles import DbtTargetSettings


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("DBT_PROFILES_DIR", str(tmp_path))
    (tmp_path / "dbt_project.yml").write_text(
        "name: demo\nprofile: demo\nversion: '1.0.0'\nconfig-version: 2\nmodel-paths: ['sql']\n", encoding="utf-8")
    (tmp_path / "profiles.yml").write_text(
        "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, host: 127.0.0.1, port: 9, user: dev, "
        "password: local, dbname: offline, schema: analytics, threads: 1}\n", encoding="utf-8")
    (tmp_path / "sql").mkdir()
    for name, sql in (("a", "select 1 as id"), ("b", "select 2 as id"),
                      ("child", "select * from {{ ref('a') }}"), ("unrelated", "select 3 as id")):
        (tmp_path / "sql" / f"{name}.sql").write_text(sql, encoding="utf-8")
    source = SimpleNamespace(con=SimpleNamespace(closed=False))
    settings = DbtTargetSettings(str(tmp_path))
    session = SimpleNamespace(
        sources={"source": source}, active_id="source", dbt_enabled=True,
        dbt_project_dir=str(tmp_path), dbt_runtime_path="", ai_allow_query_execution=True, ai_test_queries=True,
        workspace={"pages": []}, settings=settings,
        source_key=lambda source_id: "postgres:source", source_connected=lambda source_id: not source.con.closed,
        check_dbt_dispatch=lambda target: None,
    )
    session.dbt_target_settings = lambda home, source_id=None: session.settings
    return tmp_path, session


def _validate(project, model_paths=("sql/a.sql", "sql/b.sql"), **options):
    root, session = project
    defaults = dict(brownfield=False, hooks=("compile",), current=lambda: True, progress=lambda message: None, timeout=5)
    defaults.update(options)
    return asyncio.run(validate_workflow(session, "source", str(root), model_paths, **defaults))


def _event(events, invocation, name="MainReportVersion", code="A001", **data):
    events.feed(json.dumps({"info": {"name": name, "code": code, "invocation_id": invocation,
                                     "msg": "secret-output-must-not-escape"}, "data": data}).encode())


def _publish(run, events, invocation, *, missing=(), failed_test=False):
    _event(events, invocation)
    if run.verb == "list":
        for uid in run.selected_ids:
            if uid not in missing:
                _event(events, invocation, "PrintEvent", "Z052", msg=json.dumps({"unique_id": uid}))
        return
    nodes = {}
    for name in ("a", "b", "child", "unrelated"):
        uid = f"model.demo.{name}"
        path = f"sql/{name}.sql"
        nodes[uid] = dict(unique_id=uid, name=name, resource_type="model", package_name="demo",
                          original_file_path=path, fqn=["demo", name], raw_code=(run.root / path).read_text(),
                          config={"materialized": "view"}, compiled=run.verb != "parse", compiled_code="select 1 as id")
    test = "test.demo.not_null_a_id"
    nodes[test] = dict(unique_id=test, name="not_null_a_id", resource_type="test", package_name="demo",
                       original_file_path="sql/schema.yml", fqn=["demo", "not_null_a_id"], depends_on={"nodes": ["model.demo.a"]})
    unrelated = "test.demo.unrelated_id"
    nodes[unrelated] = dict(unique_id=unrelated, resource_type="test", package_name="demo", fqn=["demo", "unrelated_id"],
                            original_file_path="sql/schema.yml", depends_on={"nodes": ["model.demo.unrelated"]})
    unit = "unit_test.demo.a.a_values"
    units = {unit: dict(unique_id=unit, resource_type="unit_test", package_name="demo", fqn=["demo", "a_values"],
                        original_file_path="sql/schema.yml", depends_on={"nodes": ["model.demo.a"]})}
    manifest = {"metadata": {"invocation_id": invocation,
                              "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json",
                              "project_name": "demo", "adapter_type": "postgres"},
                "nodes": nodes, "unit_tests": units, "child_map": {"model.demo.a": ["model.demo.child", test, unit],
                    "model.demo.b": [], "model.demo.child": [], test: [], unit: []}}
    run.artifact_dir.mkdir(parents=True, exist_ok=True)
    (run.artifact_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if run.verb != "parse":
        rows = []
        for uid in run.selected_ids:
            if uid in missing:
                continue
            if uid.startswith("model."):
                if run.verb != "test":
                    rows.append({"unique_id": uid, "status": "success"})
            else:
                failed = failed_test and uid == test
                rows.append({"unique_id": uid, "status": "fail" if failed else "pass", "failures": 2 if failed else 0})
        results = {"metadata": {"invocation_id": invocation,
                                 "dbt_schema_version": "https://schemas.getdbt.com/dbt/run-results/v6.json"},
                   "args": {"profile": "demo", "target": "dev", "profiles_dir": str(run.target.profiles_dir),
                            "which": run.verb, "select": run.selector.split(), "indirect_selection": "empty"}, "results": rows}
        (run.artifact_dir / "run_results.json").write_text(json.dumps(results), encoding="utf-8")


def _execution(monkeypatch, *, change=None, missing=(), failed_test=False):
    calls = []

    async def execute(run, args, events):
        calls.append(run)
        _publish(run, events, str(UUID(int=len(calls))), missing=missing, failed_test=failed_test)
        if change:
            change(run)
        return int(failed_test and run.verb in {"build", "test"})

    monkeypatch.setattr(runtime, "_execute", execute)
    return calls


def test_brownfield_order_and_scoped_build(project, monkeypatch):
    calls = _execution(monkeypatch)
    result = _validate(project, brownfield=True, hooks=("compile", "build"))
    assert result.success, result.feedback
    assert [run.verb for run in calls] == ["parse", "compile", "build"]
    assert set(calls[1].selected_ids) == {"model.demo.a", "model.demo.b", "model.demo.child"}
    assert set(calls[2].selected_ids) == {"model.demo.a", "model.demo.b", "test.demo.not_null_a_id", "unit_test.demo.a.a_values"}
    assert calls[1].args[calls[1].args.index("--select") + 1:] == (
        "package:demo,path:sql/a.sql,fqn:demo.a,resource_type:model",
        "package:demo,path:sql/b.sql,fqn:demo.b,resource_type:model",
        "package:demo,path:sql/child.sql,fqn:demo.child,resource_type:model")
    assert result.statuses == {"parse": "passed", "compile": "passed", "build": "passed",
                               "list": "not-run", "run": "not-run", "test": "not-run"}
    assert not (project[0] / "target").exists()
    assert all(not run.artifact_dir.exists() for run in calls)
    assert all("--full-refresh" not in run.args for run in calls)


def test_greenfield_compiles_only_changed_models_without_running_tests(project, monkeypatch):
    calls = _execution(monkeypatch)
    result = _validate(project)
    assert result.success, result.feedback
    assert [run.verb for run in calls] == ["parse", "compile"]
    assert calls[1].selected_ids == ("model.demo.a", "model.demo.b")
    assert not calls[1].project_compile
    assert result.statuses == {"parse": "passed", "compile": "passed", "build": "not-run",
                               "list": "not-run", "run": "not-run", "test": "not-run"}


@pytest.mark.parametrize("verb", ["run", "build", "test"])
def test_execution_permission_denial_never_starts_parse(project, monkeypatch, verb):
    calls = _execution(monkeypatch)
    project[1].ai_allow_query_execution = False
    result = _validate(project, hooks=("list", verb))
    assert not result.success and not result.retryable and not calls
    assert "denied" in result.feedback


def test_all_hooks_run_only_in_configured_order(project, monkeypatch):
    calls = _execution(monkeypatch)
    hooks = ("run", "list", "test", "build", "compile")
    result = _validate(project, hooks=hooks, brownfield=True)
    assert result.success, result.feedback
    assert [run.verb for run in calls] == ["parse", *hooks]
    assert len({run.artifact_dir for run in calls}) == len(calls)
    assert set(result.statuses.values()) == {"passed"}
    for run in calls[1:]:
        assert run.args[run.args.index("--indirect-selection") + 1] == "empty"
        assert run.verb in run.args and "--select" in run.args
        models = {"model.demo.a", "model.demo.b"}
        if run.verb == "compile":
            models.add("model.demo.child")
        elif run.verb in {"test", "build"}:
            models.update(("test.demo.not_null_a_id", "unit_test.demo.a.a_values"))
        assert set(run.selected_ids) == models


def test_empty_configuration_is_save_only(project, monkeypatch):
    calls = _execution(monkeypatch)
    result = _validate(project, hooks=(), current=lambda: False)
    assert result.success and not calls and set(result.statuses.values()) == {"not-run"}


@pytest.mark.parametrize("hooks", ["run", ["compile"], ("--help",), ("parse",), ("run", "run"), ([],), None])
def test_invalid_hook_sequence_never_starts_parse(project, monkeypatch, hooks):
    calls = _execution(monkeypatch)
    result = _validate(project, hooks=hooks)
    assert not result.success and not result.retryable and not calls
    assert set(result.statuses.values()) == {"not-run"}


def test_no_matching_tests_is_not_a_passed_test(project, monkeypatch):
    calls = _execution(monkeypatch)
    result = _validate(project, model_paths=("sql/b.sql",), hooks=("test", "list"))
    assert result.success and result.statuses["test"] == "no-matching-tests"
    assert [run.verb for run in calls] == ["parse", "test", "list"]
    assert calls[1].selected_ids == ("model.demo.b",)


@pytest.mark.parametrize("hook,missing", [("list", "model.demo.b"), ("run", "model.demo.a"),
                                           ("test", "test.demo.not_null_a_id"), ("build", "unit_test.demo.a.a_values")])
def test_incomplete_hook_evidence_stops_the_sequence(project, monkeypatch, hook, missing):
    calls = _execution(monkeypatch, missing=(missing,))
    result = _validate(project, hooks=(hook, "compile"))
    assert not result.success and result.statuses[hook] == "failed" and result.statuses["compile"] == "not-run"
    assert [run.verb for run in calls] == ["parse", hook]


@pytest.mark.parametrize("hook,unexpected", [("list", "test.demo.unrelated_id"), ("test", "model.demo.a"),
                                             ("build", "test.demo.unrelated_id")])
def test_extraneous_nodes_invalidate_hook_evidence(project, monkeypatch, hook, unexpected):
    async def execute(run, args, events):
        invocation = str(UUID(int=1 if run.verb == "parse" else 2))
        _publish(run, events, invocation)
        if run.verb == "list":
            _event(events, invocation, "PrintEvent", "Z052", msg=json.dumps({"unique_id": unexpected}))
        elif run.verb == hook:
            path = run.artifact_dir / "run_results.json"
            results = json.loads(path.read_text())
            results["results"].append({"unique_id": unexpected, "status": "success"})
            path.write_text(json.dumps(results))
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    result = _validate(project, hooks=(hook, "run"))
    assert not result.success and result.statuses[hook] == "failed" and result.statuses["run"] == "not-run"


def test_ambiguous_package_less_test_fqn_cannot_dispatch(project, monkeypatch):
    calls = []

    async def execute(run, args, events):
        calls.append(run.verb)
        _publish(run, events, str(UUID(int=len(calls))))
        if run.verb == "parse":
            path = run.artifact_dir / "manifest.json"
            manifest = json.loads(path.read_text())
            manifest["nodes"]["test.demo.unrelated_id"]["fqn"] = ["demo", "demo", "not_null_a_id"]
            path.write_text(json.dumps(manifest))
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    result = _validate(project, hooks=("test",))
    assert not result.success and not result.retryable and calls == ["parse"]


@pytest.mark.parametrize("revoke_at", [None, "parse", "list"])
def test_query_testing_gate_can_stop_at_each_boundary(project, monkeypatch, revoke_at):
    project[1].ai_test_queries = revoke_at is not None
    def revoke(run):
        if run.verb == revoke_at:
            project[1].ai_test_queries = False
    calls = _execution(monkeypatch, change=revoke)
    result = _validate(project, hooks=("list", "run"))
    assert not result.success and not result.retryable
    assert [run.verb for run in calls] == {None: [], "parse": ["parse"], "list": ["parse", "list"]}[revoke_at]


@pytest.mark.parametrize("kind", ["disabled", "disconnected", "stale", "protected"])
def test_revoked_dispatch_never_executes(project, monkeypatch, kind):
    calls = _execution(monkeypatch)
    session = project[1]
    if kind == "disabled":
        session.dbt_enabled = False
    elif kind == "disconnected":
        session.sources["source"].con.closed = True
    elif kind == "protected":
        def denied(target):
            raise DbtError("PROTECTED dbt target: command blocked.")
        session.check_dbt_dispatch = denied
    result = _validate(project, current=lambda: kind != "stale")
    assert not result.success and not result.retryable and not calls


@pytest.mark.parametrize("kind", ["target", "runtime", "profile", "model", "yaml", "added", "package", "environment"])
def test_inputs_changed_after_parse_never_compile(project, monkeypatch, kind):
    root, session = project
    (root / "sql/schema.yml").write_text("version: 2\n", encoding="utf-8")
    packages = root / "dbt_packages/local/macros"
    packages.mkdir(parents=True)
    (packages / "m.sql").write_text("{% macro m() %}1{% endmacro %}", encoding="utf-8")

    def change(run):
        if kind == "target":
            session.settings = DbtTargetSettings(str(root), "other")
        elif kind == "runtime":
            session.dbt_runtime_path = "other-runtime"
        elif kind == "environment":
            monkeypatch.setenv("DBT_PG_DATABASE", "other")
        else:
            path = {"profile": root / "profiles.yml", "model": root / "sql/a.sql", "yaml": root / "sql/schema.yml",
                    "added": root / "sql/new.sql", "package": packages / "m.sql"}[kind]
            path.write_text("changed\n", encoding="utf-8")

    calls = _execution(monkeypatch, change=change)
    result = _validate(project)
    assert not result.success and not result.retryable
    assert [run.verb for run in calls] == ["parse"]


def test_unsaved_linked_draft_blocks_validation(project, monkeypatch):
    root, session = project
    session.workspace["pages"] = [{"document": "select unsaved", "dbt_file": {
        "project_dir": str(root), "path": "sql/a.sql", "revision": DbtFiles(root).read("sql/a.sql").revision}}]
    calls = _execution(monkeypatch)
    result = _validate(project)
    assert not result.success and not calls and "unpublished" in result.feedback


@pytest.mark.parametrize("paths", [("models/a.sql",), ("sql/missing.sql",), ("sql/*.sql",), (), ("sql/a.sql", "sql/a.sql")])
def test_only_exact_existing_configured_model_paths_are_accepted(project, paths):
    with pytest.raises(DbtError):
        runtime.prepare_dbt_models(str(project[0]), paths, project[1].settings)


def test_zero_exit_without_manifest_is_not_parse_success(project, monkeypatch):
    async def execute(run, args, events):
        _event(events, str(UUID(int=1)))
        return 0
    monkeypatch.setattr(runtime, "_execute", execute)
    result = _validate(project)
    assert not result.success and result.statuses["parse"] == "failed" and result.statuses["compile"] == "not-run"


def test_missing_selected_compile_result_is_not_success(project, monkeypatch):
    calls = _execution(monkeypatch, missing=("model.demo.b",))
    result = _validate(project, hooks=("compile", "build"))
    assert not result.success and result.statuses["compile"] == "failed"
    assert [run.verb for run in calls] == ["parse", "compile"]


@pytest.mark.parametrize("hook", ["test", "build"])
def test_test_failure_is_distinct_and_repairable(project, monkeypatch, hook):
    calls = _execution(monkeypatch, failed_test=True)
    result = _validate(project, hooks=("compile", hook, "run"))
    assert [run.verb for run in calls] == ["parse", "compile", hook] and not result.success and result.retryable
    assert result.statuses["compile"] == "passed" and result.statuses["run"] == "not-run"
    assert result.statuses[hook] == "failed"
    assert result.statuses["build" if hook == "test" else "test"] == "not-run"
    assert "2 failures" in result.feedback


@pytest.mark.parametrize("message,classification", [
    ("Compilation Error in model a (sql/a.sql): no such column: secret-password", "Column not found"),
    ("Error parsing sql/schema.yml: mapping values are not allowed here secret-password", "Invalid YAML"),
    ("Compilation Error in model a (sql/a.sql): depends on a node named secret-password", "Unresolved dbt reference"),
])
def test_repair_feedback_is_classified_bounded_and_has_safe_locations(project, monkeypatch, message, classification):
    (project[0] / "sql/schema.yml").write_text("version: 2\n", encoding="utf-8")

    async def execute(run, args, events):
        invocation = str(UUID(int=1))
        _event(events, invocation)
        _event(events, invocation, "MainEncounteredError", "Z002", exc=message)
        return 1

    monkeypatch.setattr(runtime, "_execute", execute)
    result = _validate(project)
    assert not result.success and result.retryable
    assert classification in result.feedback and "sql/" in result.feedback
    assert "secret-password" not in result.feedback and "secret-output" not in result.feedback
    assert len(result.feedback) <= 4096


@pytest.mark.parametrize("mode", ["timeout", "stale", "cancel"])
def test_active_execution_is_cancelled_and_awaited(project, monkeypatch, mode):
    started, finished = asyncio.Event(), asyncio.Event()
    live = True

    async def execute(run, args, events):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            finished.set()

    monkeypatch.setattr(runtime, "_execute", execute)

    async def scenario():
        nonlocal live
        root, session = project
        task = asyncio.create_task(validate_workflow(session, "source", str(root), ("sql/a.sql",),
                                  brownfield=False, hooks=("list", "build"), current=lambda: live,
                                  progress=lambda _: None, timeout=0.15 if mode == "timeout" else 5))
        await started.wait()
        if mode == "stale":
            live = False
        elif mode == "cancel":
            task.cancel()
        if mode == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert not result.success and not result.retryable
            assert result.statuses["parse"] == ("timeout" if mode == "timeout" else "stopped")
        assert finished.is_set()

    asyncio.run(scenario())


def test_parse_manifest_evidence_is_not_compile_or_test_evidence(project):
    root, session = project
    run = runtime.prepare_dbt_models(str(root), ("sql/a.sql", "sql/b.sql"), session.settings)

    async def parse():
        async with asyncio.timeout(20):
            return await run.execute()

    result = asyncio.run(parse())
    assert result.exit_code == 0 and result.manifest_revision, result.message
    assert not result.artifact_revision and not result.nodes and not result.compiled_sql
    scoped = runtime.select_dbt_models(run, result, downstream=True)
    assert set(scoped.selected_ids) == {"model.demo.a", "model.demo.b", "model.demo.child"}
    assert "--select" in scoped.args and not scoped.project_compile
    assert not (run.artifact_dir / "run_results.json").exists()


def test_native_core_list_and_empty_test_without_a_warehouse(project):
    # The profile points at a closed port. Neither listing nor an empty test selection needs it.
    result = _validate(project, hooks=("list", "test"), timeout=30)
    assert result.success, result.feedback
    assert result.statuses["list"] == "passed" and result.statuses["test"] == "no-matching-tests"
    assert result.statuses["compile"] == result.statuses["run"] == result.statuses["build"] == "not-run"
    assert not (project[0] / "target").exists()


def test_parse_rejects_stale_or_mismatched_manifest(project, monkeypatch):
    root, session = project
    run = runtime.prepare_dbt_models(str(root), ("sql/a.sql",), session.settings)

    async def execute(planned, args, events):
        _publish(planned, events, str(UUID(int=1)))
        path = planned.artifact_dir / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["metadata"]["invocation_id"] = str(UUID(int=2))
        path.write_text(json.dumps(manifest))
        return 0

    monkeypatch.setattr(runtime, "_execute", execute)
    result = asyncio.run(run.execute())
    assert result.exit_code == 0 and not result.manifest_revision
    assert "No fresh" in result.message


def test_workflow_clears_ambient_full_refresh(project, monkeypatch):
    monkeypatch.setenv("DBT_FULL_REFRESH", "true")
    monkeypatch.setenv("DBT_ENGINE_FULL_REFRESH", "true")
    run = runtime.prepare_dbt_models(str(project[0]), ("sql/a.sql",), project[1].settings)
    assert "DBT_FULL_REFRESH" not in run._env() and "DBT_ENGINE_FULL_REFRESH" not in run._env()


def test_compile_permission_does_not_require_build_permission(project, monkeypatch):
    project[1].ai_allow_query_execution = False
    calls = _execution(monkeypatch)
    result = _validate(project)
    assert result.success and [run.verb for run in calls] == ["parse", "compile"]


def test_build_permission_revoked_after_compile_stops_before_build(project, monkeypatch):
    def revoke(run):
        if run.verb == "compile":
            project[1].ai_allow_query_execution = False
    calls = _execution(monkeypatch, change=revoke)
    result = _validate(project, hooks=("compile", "build"))
    assert not result.success and not result.retryable
    assert [run.verb for run in calls] == ["parse", "compile"]
    assert result.statuses["build"] == "not-run"


def test_dirty_page_added_after_parse_revokes_approval(project, monkeypatch):
    root, session = project
    def dirty(run):
        session.workspace["pages"].append({"document": "select unsaved", "dbt_file": {
            "project_dir": str(root), "path": "sql/a.sql", "revision": ""}})
    calls = _execution(monkeypatch, change=dirty)
    result = _validate(project)
    assert not result.success and not result.retryable
    assert [run.verb for run in calls] == ["parse"] and "draft changed" in result.feedback


@pytest.mark.parametrize("corruption", ["ambiguous-fqn", "missing-root", "incomplete-graph", "wrong-scope"])
def test_incomplete_or_broad_selection_evidence_is_rejected(project, monkeypatch, corruption):
    calls = []
    async def execute(run, args, events):
        calls.append(run.verb)
        _publish(run, events, str(UUID(int=len(calls))))
        if corruption == "wrong-scope" and run.verb == "compile":
            path = run.artifact_dir / "run_results.json"
            artifact = json.loads(path.read_text())
            artifact["args"]["select"] = ["*"]
        else:
            path = run.artifact_dir / "manifest.json"
            artifact = json.loads(path.read_text())
            if corruption == "ambiguous-fqn":
                artifact["nodes"]["model.demo.unrelated"]["fqn"] = ["demo", "a", "nested"]
            elif corruption == "missing-root":
                del artifact["nodes"]["model.demo.a"]
            elif corruption == "incomplete-graph":
                del artifact["child_map"]["model.demo.a"]
        path.write_text(json.dumps(artifact))
        return 0
    monkeypatch.setattr(runtime, "_execute", execute)
    result = _validate(project, brownfield=True, hooks=("compile", "build"))
    assert not result.success and not result.retryable
    assert calls == (["parse", "compile"] if corruption == "wrong-scope" else ["parse"])
    assert result.statuses["build"] == "not-run"


def test_project_only_workspace_can_validate_its_dbt_target(project, monkeypatch):
    session = project[1]
    session.sources["source"].con = None
    session.source_key = lambda source_id: "dbt:project"
    session.source_connected = lambda source_id: False
    calls = _execution(monkeypatch)
    result = _validate(project)
    assert result.success and [run.verb for run in calls] == ["parse", "compile"]


@pytest.mark.parametrize("kind,success", [("native-authored", True), ("edited-preview", False),
                                         ("ambiguous-preview", False), ("stale-baseline", False)])
def test_initial_preview_dirtiness_uses_authored_identity(project, monkeypatch, kind, success):
    root, session = project
    saved = DbtFiles(root).read("sql/a.sql")
    views = {"project_dir": str(root), "sql": saved.text, "jinja": "{{ config(tags=['x']) }} " + saved.text}
    document = views["jinja"]
    if kind == "edited-preview":
        document = "select edited_preview"
        views["authored"] = saved.text
    elif kind == "ambiguous-preview":
        document = views["sql"] = views["jinja"] = "select ambiguous"
        views["authored"] = saved.text
    session.workspace["pages"] = [{"document": document, "dbt_views": views, "dbt_file": {
        "project_dir": str(root), "path": "sql/a.sql", "revision": "" if kind == "stale-baseline" else saved.revision}}]
    calls = _execution(monkeypatch)
    result = _validate(project)
    assert result.success == success, result.feedback
    assert [run.verb for run in calls] == (["parse", "compile"] if success else [])
