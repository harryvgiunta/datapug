import asyncio
import json
import os
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from jinja2 import Environment

from datapug import dbt_run as runtime
from datapug.dbt import DbtError
from datapug.dbt_files import file_revision
from datapug.dbt_profiles import DbtTargetSettings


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


def _artifacts(run, *, invocation=_CURRENT, raw=_SQL.strip(), extra=()):
    run.artifact_dir.mkdir(parents=True, exist_ok=True)
    model = {"unique_id": "model.demo.report", "name": "report", "resource_type": "model", "package_name": "demo",
             "original_file_path": _MODEL.replace("/", "\\"), "raw_code": raw, "compiled_code": "select 1 as compiled",
             "compiled": True}
    nodes = {model["unique_id"]: model}
    rows = [{"unique_id": model["unique_id"], "status": "success"}]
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
        runtime.dbt_named_selectors(str(nested))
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
    from datapug.dbt_setup import _profile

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
    assert result.invocation_id == _CURRENT and not result.nodes[0].test_revision and len(result.nodes[1].test_revision) == 64
    assert "some-secret" not in repr(result)


def test_preview_is_literal_and_empty_rows_are_a_verified_result(project, monkeypatch):
    sql = "SELECT '{{ password }}', '{% endraw %}', '💡', '\\x27' -- comment\r\n"
    run = _plan(project, "show", model=False, preview_sql=sql)
    progress = []

    async def execute(plan, args, events):
        template = args[args.index("--inline") + 1]
        assert Environment().from_string(template).render(password="wrong") == sql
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
