"""Exercises the SQL/dbt split, profile consent, and late destination changes via the TUI."""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from psycopg.pq import TransactionStatus
from textual.widgets import Button, Input, OptionList, Select, Static

from datapug.command_runner import CommandSpec, CommandRunnerError, apply_dbt_runtime_to_spec, resolve_dbt_command_context
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug_dbt.dbt_run import DbtRun, DbtRunResult
from datapug.engine import DataSource, close_source
from datapug.source_keys import POSTGRES_FIELDS
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtRunOptionsForm
from datapug_dbt.tui.dbt_targets import ProfileLogin, TargetPicker
from datapug.tui.palette import view_for
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_dbt_postgres_workflow import developer_database as developer_database
from tests.test_execution_destinations import settle
from tests.test_native_tui import async_test


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    for name in ("DBT_ENGINE_PROFILES_DIR", "DBT_ENGINE_TARGET", "DBT_TARGET", "DBT_PROFILES_DIR"):
        monkeypatch.delenv(name, raising=False)
    home = project(tmp_path, extra={"profile": "analytics"})
    put(home, "profiles.yml", """analytics:
  target: dev
  outputs:
    dev:
      type: postgres
      host: dev.example
      port: 5432
      dbname: sandbox
      user: analyst
      schema: dbt_me
      sslmode: require
      password: "{{ env_var('DBT_ENV_SECRET_DEV_PASS') }}"
    staging:
      type: postgres
      host: staging.example
      dbname: staging
      user: reviewer
      schema: reports
      sslmode: require
      password: literal-stage-password
""")
    put(home, "models/orders.sql", "select 1 as orders\n")
    return home


@pytest.fixture
def pg_logins(monkeypatch):
    logins = []

    def connect(session, **fields):
        logins.append(fields)
        info = SimpleNamespace(transaction_status=TransactionStatus.IDLE, dbname=fields["database"],
                               host=fields["host"], port=fields["port"], user=fields["user"])
        return DataSource(session.next_source_id(fields["database"]), fields["display"], "", "postgres-live", "postgres",
                          con=Mock(closed=False, info=info), postgres={k: str(fields[k]) for k in POSTGRES_FIELDS},
                          default_schema=fields["schema"])

    monkeypatch.setattr(Session, "build_postgres_source", connect)
    return logins


def selected_name(app: DataPugApp) -> str:
    target = app._destination_target
    assert target is not None
    return target.name


async def choose_both(app, pilot, row):
    await pilot.press("alt+e", row)
    assert isinstance(app.screen, TargetPicker)
    assert await pilot.click("#target-both")
    await pilot.pause()


@async_test
async def test_two_profile_workspaces_retain_drafts_and_use_current_credentials(checkout, pg_logins,
                                                                                monkeypatch, credential_backend):
    monkeypatch.setenv("DBT_ENV_SECRET_DEV_PASS", "dev-only-password")
    session = Session(dbt_root=checkout)
    project_key = session.source_key()
    app = DataPugApp(session)
    async with app.run_test(size=(130, 46)) as pilot:
        await settle(app, pilot)
        app.editor.load_text("select 'project'")
        await pilot.press("ctrl+enter")
        assert await pilot.click("#dest-from-target")
        assert isinstance(app.screen, ProfileLogin)
        assert not pg_logins and not app.screen.query_one(Input).value
        assert "dev-only-password" not in "".join(str(w.content) for w in app.screen.query(Static))
        await pilot.press("escape")
        assert session.source_key() == project_key and not pg_logins
        await pilot.press("ctrl+enter")
        assert await pilot.click("#dest-from-target")
        assert await pilot.click("#profile-connect")
        await settle(app, pilot)
        dev = session.source_key()
        assert dev != project_key and session.source_connected() and not session.history
        assert pg_logins[0]["password"] == "dev-only-password"
        assert session.source.default_schema == "dbt_me" and session.source.postgres["sslmode"] == "require"
        app.editor.load_text("select 'dev'")
        await choose_both(app, pilot, "end")
        assert await pilot.click("#dest-from-target")
        assert await pilot.click("#profile-connect")
        await settle(app, pilot)
        stage = session.source_key()
        assert stage not in (project_key, dev) and selected_name(app) == "staging"
        assert pg_logins[1]["password"] == "literal-stage-password"
        app.editor.load_text("select 'stage'")
        await choose_both(app, pilot, "home")
        assert app.screen.query_one("#project-postgres", Select).value == dev
        assert await pilot.click("#dest-open")
        await settle(app, pilot)
        assert session.source_key() == dev and app.editor.text == "select 'dev'"
        assert selected_name(app) == "dev" and len(pg_logins) == 2
        assert not session.history and not session.postgres_profiles and not credential_backend.values
    stored = (session.storage_path.parent / "workspace.json").read_text(encoding="utf-8")
    assert "dev-only-password" not in stored and "literal-stage-password" not in stored

    monkeypatch.setenv("DBT_ENV_SECRET_DEV_PASS", "rotated-password")
    reopened = Session()
    app = DataPugApp(reopened)
    async with app.run_test(size=(130, 46)) as pilot:
        await settle(app, pilot)
        assert reopened.source_key() == dev and not reopened.source_connected() and len(pg_logins) == 2
        app._reconnect_active_source()
        await pilot.pause()
        assert isinstance(app.screen, ProfileLogin)
        assert await pilot.click("#profile-connect")
        await settle(app, pilot)
        assert reopened.source_key() == dev and reopened.source_connected()
        assert pg_logins[-1]["password"] == "rotated-password"
        await choose_both(app, pilot, "end")
        assert app.screen.query_one("#project-postgres", Select).value == stage
        assert await pilot.click("#dest-open")
        await pilot.pause()
        assert isinstance(app.screen, ProfileLogin)
        await pilot.press("escape")
        assert reopened.source_key() == dev and app.editor.text == "select 'dev'"
        assert app.select_source(project_key)
        await settle(app, pilot)
        assert app.editor.text == "select 'project'" and not reopened.history


@async_test
async def test_missing_auth_manual_entry_and_changed_profile_do_not_redirect(checkout, pg_logins, monkeypatch):
    monkeypatch.delenv("DBT_ENV_SECRET_DEV_PASS", raising=False)
    session = Session(dbt_root=checkout)
    app = DataPugApp(session)
    async with app.run_test(size=(116, 42)) as pilot:
        await settle(app, pilot)
        await pilot.press("ctrl+enter")
        assert await pilot.click("#dest-from-target")
        assert await pilot.click("#profile-connect")
        assert not pg_logins and "DBT_ENV_SECRET_DEV_PASS" in str(app.screen.query_one("#profile-error", Static).content)
        entry = app.screen.query_one("#profile-password", Input)
        assert entry.password
        entry.value = "manual-only-password"
        await pilot.press("enter")
        await settle(app, pilot)
        key = session.source_key()
        assert pg_logins[0]["password"] == "manual-only-password" and session.source_connected()
    profile = checkout / "profiles.yml"
    profile.write_text(profile.read_text().replace("dev.example", "other.example"))
    app = DataPugApp(Session())
    async with app.run_test(size=(116, 42)) as pilot:
        await settle(app, pilot)
        app._reconnect_active_source()
        await pilot.pause()
        assert app.session.source_key() == key and not app.session.source_connected()
        assert app.screen is app.screen_stack[0] and len(pg_logins) == 1
        assert "manual-only-password" not in (session.storage_path.parent / "workspace.json").read_text(encoding="utf-8")


@async_test
async def test_quick_picker_changes_only_dbt_and_follows_defaults(checkout, pg_logins, monkeypatch):
    monkeypatch.setenv("DBT_ENV_SECRET_DEV_PASS", "one-use")
    app = DataPugApp(Session(dbt_root=checkout))
    async with app.run_test(size=(113, 38)) as pilot:
        await settle(app, pilot)
        await pilot.press("ctrl+enter")
        assert await pilot.click("#dest-from-target") and await pilot.click("#profile-connect")
        await settle(app, pilot)
        session = app.session
        source = session.source
        app.editor.load_text("select 'keep this'")
        assert await pilot.click("#dbt-destination")
        assert isinstance(app.screen, TargetPicker)
        await pilot.press("end", "escape")
        assert selected_name(app) == "dev"
        await pilot.press("alt+e", "end", "enter")
        await settle(app, pilot)
        assert selected_name(app) == "staging" and session.source is source
        assert app.editor.text == "select 'keep this'" and len(pg_logins) == 1
        assert session.dbt_target_settings(str(checkout)).override == "staging"
        assert Session().dbt_target_settings(str(checkout)).override == "staging"
        await pilot.press("alt+e", "home", "enter")
        await settle(app, pilot)
        assert selected_name(app) == "dev" and not session.dbt_target_settings(str(checkout)).override
        assert not app.runs.records and not session.history
        assert app.set_dbt_enabled(False)
        await pilot.press("alt+e")
        assert app.screen is app.screen_stack[0] and not app.query_one("#dbt-destination").display
        assert session.source is source and not view_for(session, "\\dbt-target", "\\dbt-target", 11)


@async_test
async def test_preview_and_run_once_use_reviewed_target_without_retargeting(checkout, monkeypatch):
    calls = []

    async def nodes(plan, *, complete=False):
        calls.append(("list", plan.target.name))
        return ("model.demo.orders",), 1

    async def execute(plan, progress=None, *, node_progress=None):
        calls.append((plan.verb, plan.target.name))
        return DbtRunResult(0)

    monkeypatch.setattr(DbtRun, "list_nodes", nodes)
    monkeypatch.setattr(DbtRun, "execute", execute)
    app = DataPugApp(Session(dbt_root=checkout))
    async with app.run_test(size=(150, 50)) as pilot:
        await settle(app, pilot)
        await pilot.press("alt+e", "end")
        assert await pilot.click("#target-once")
        form = app.runs_panel.query_one(DbtRunOptionsForm)
        assert "analytics / staging" in str(form.query_one("#dbt-run-once", Static).content)
        form.query_one("#dbt-run-options-select", Input).value = "orders"
        assert await pilot.click("#dbt-run-options-preview")
        await settle(app, pilot)
        assert form.reviewed and form.reviewed.target and form.reviewed.target.name == "staging"
        target = form.reviewed.target
        assert selected_name(app) == "dev"
        app.session.save_workspace(protected_dbt_outputs={target.protection_key: True})
        assert await pilot.click("#dbt-run-options-run")
        await settle(app, pilot)
        assert calls == [("list", "staging")] and not app.runs.records
        app.session.save_workspace(protected_dbt_outputs={})
        assert await pilot.click("#dbt-run-options-run")
        await settle(app, pilot)
        assert calls == [("list", "staging"), ("build", "staging")]
        assert app.runs.records[0].target == "analytics / staging" and selected_name(app) == "dev"
        assert not app.session.dbt_target_settings(str(checkout)).override
        assert await pilot.click("#runs-rerun")
        await settle(app, pilot)
        assert calls[-2:] == [("build", "staging"), ("build", "staging")]


@async_test
async def test_picker_rechecks_displayed_profile_and_busy_state(checkout, pg_logins):
    app = DataPugApp(Session(dbt_root=checkout))
    async with app.run_test(size=(120, 42)) as pilot:
        await settle(app, pilot)
        old = app._destination_target
        app.session.busy = "SQL query running"
        await pilot.press("alt+e")
        assert app.screen is app.screen_stack[0]
        app.session.busy = ""
        await pilot.press("alt+e", "end")
        assert app.screen.query_one(OptionList).has_focus
        profile = checkout / "profiles.yml"
        profile.write_text(profile.read_text().replace("staging.example", "elsewhere.example"))
        await pilot.press("enter")
        await settle(app, pilot)
        assert app._destination_target == old and not app.session.dbt_target_settings(str(checkout)).override
        assert not pg_logins and not app.runs.records
        app._refresh_dbt_destination()
        await settle(app, pilot)
        profile_data = app.session.dbt_target_settings(str(checkout)).profile(checkout, {"profile": "analytics"})
        assert profile_data is not None
        target = profile_data.select("staging")
        app.session.save_workspace(protected_dbt_outputs={target.protection_key: True})
        await pilot.press("alt+e", "end")
        assert app.screen.query_one("#target-once", Button).disabled
        await pilot.press("enter")
        await settle(app, pilot)
        assert "PROTECTED" in str(app.query_one("#dbt-destination", Static).content)


def test_terminal_guard_uses_same_target_as_both_generations_of_core(checkout, monkeypatch):
    from datapug import command_runner
    from datapug_dbt import dbt_profiles

    monkeypatch.setenv("DBT_ENGINE_TARGET", "staging")
    monkeypatch.setenv("DBT_ENGINE_PROFILES_DIR", str(checkout / "other"))
    ctx = resolve_dbt_command_context(checkout, target_settings=DbtTargetSettings(str(checkout), "dev"))
    session = Session(dbt_root=checkout)
    other = DbtTargetSettings(str(checkout), "staging").resolve(checkout, {"profile": "analytics"})
    assert other is not None
    session.save_workspace(protected_dbt_outputs={other.protection_key: True})
    spec = CommandSpec(("dbt", "run"), checkout)
    routed = apply_dbt_runtime_to_spec(spec, ctx, guard=session.check_dbt_dispatch)
    env = routed.env_overrides
    assert env is not None
    assert env["DBT_TARGET"] == env["DBT_ENGINE_TARGET"] == "dev"
    assert env["DBT_PROFILES_DIR"] == env["DBT_ENGINE_PROFILES_DIR"] == str(checkout)
    for name in ("DBT_ENGINE_TARGET", "DBT_TARGET"):
        with pytest.raises(CommandRunnerError, match="PROTECTED"):
            apply_dbt_runtime_to_spec(CommandSpec(spec.argv, checkout, env_overrides={name: "staging"}), ctx,
                                      guard=session.check_dbt_dispatch)

    # Clearing DBT_TARGET to "" must evaluate profiles.yml's default, never bypass
    # protection via an unprotected os.environ["DBT_TARGET"].
    profiles = checkout / "profiles.yml"
    profiles.write_text(profiles.read_text(encoding="utf-8").replace("target: dev", "target: staging"), encoding="utf-8")
    monkeypatch.setenv("DBT_TARGET", "dev")
    monkeypatch.delenv("DBT_ENGINE_TARGET", raising=False)
    staging_target = DbtTargetSettings(str(checkout), "staging").resolve(checkout, {"profile": "analytics"})
    assert staging_target is not None
    session.save_workspace(protected_dbt_outputs={staging_target.protection_key: True})
    ctx_dev = resolve_dbt_command_context(checkout, target_settings=DbtTargetSettings(str(checkout), "dev"))
    with pytest.raises(CommandRunnerError, match="PROTECTED"):
        apply_dbt_runtime_to_spec(CommandSpec(spec.argv, checkout, env_overrides={"DBT_TARGET": ""}), ctx_dev,
                                  guard=session.check_dbt_dispatch)

    # Exercise Windows env merging and lookup without switching pathlib to Windows paths on POSIX.
    windows_os = SimpleNamespace(name="nt", environ=os.environ, path=os.path, sep=os.sep, altsep=os.altsep)
    monkeypatch.setattr(command_runner, "os", windows_os)
    monkeypatch.setattr(dbt_profiles, "os", windows_os)
    routed_win = apply_dbt_runtime_to_spec(CommandSpec(spec.argv, checkout, env_overrides={"dbt_target": "dev"}), ctx_dev,
                                           guard=session.check_dbt_dispatch)
    assert routed_win.env_overrides is not None
    folded = [k.upper() for k in routed_win.env_overrides]
    assert len(folded) == len(set(folded))
    assert routed_win.env_overrides["DBT_TARGET"] == routed_win.env_overrides["DBT_ENGINE_TARGET"] == "dev"
    with pytest.raises(CommandRunnerError, match="PROTECTED"):
        apply_dbt_runtime_to_spec(CommandSpec(spec.argv, checkout, env_overrides={"dbt_target": "staging"}), ctx_dev,
                                  guard=session.check_dbt_dispatch)


@async_test
async def test_dbt_target_palette_and_click_and_runs_panel_sync(checkout, tmp_path, monkeypatch):
    calls = []

    async def nodes(plan, *, complete=False):
        calls.append(("list", plan.target.name))
        return ("model.demo.orders",), 1

    async def execute(plan, progress=None, *, node_progress=None):
        calls.append((plan.verb, plan.target.name))
        return DbtRunResult(0)

    monkeypatch.setattr(DbtRun, "list_nodes", nodes)
    monkeypatch.setattr(DbtRun, "execute", execute)
    other_parent = tmp_path / "other"
    other_parent.mkdir()
    other = project(other_parent, extra={"profile": "analytics"})
    put(other, "models/other.sql", "select 2\n")

    app = DataPugApp(Session(dbt_root=checkout))
    async with app.run_test(size=(150, 50)) as pilot:
        await settle(app, pilot)
        # Right-click on destination strip must not open TargetPicker.
        await pilot.click("#dbt-destination", button=3)
        await pilot.pause()
        assert app.screen is app.screen_stack[0]

        # Run a selection on dev, then open a second selection form, then switch target via \dbt-target.
        app.action_dbt_selection()
        await settle(app, pilot)
        form = app.runs_panel.query_one(DbtRunOptionsForm)
        form.query_one("#dbt-run-options-select", Input).value = "orders"
        assert await pilot.click("#dbt-run-options-preview")
        await settle(app, pilot)
        assert await pilot.click("#dbt-run-options-run")
        await settle(app, pilot)
        assert app.runs.can_repeat(app.runs.records[0].id)
        assert app.runs_panel.query_one("#runs-rerun", Button).display

        # Open a stale selection form and an unrelated project's file, then invoke \dbt-target.
        app.action_dbt_selection()
        await settle(app, pilot)
        assert app.runs_panel.query(DbtRunOptionsForm)
        app._dbt_file = {"project_dir": str(other), "path": "models/other.sql", "revision": ""}
        app._dispatch_command("dbt-target")
        await pilot.pause()
        assert isinstance(app.screen, TargetPicker)
        await pilot.press("end", "enter")
        await settle(app, pilot)
        assert selected_name(app) == "staging"
        assert not app.runs_panel.query(DbtRunOptionsForm)
        assert not app.runs.can_repeat(app.runs.records[0].id)
        assert not app.runs_panel.query_one("#runs-rerun", Button).display


@async_test
async def test_dbt_target_palette_without_project_home_reports_status(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(120, 42)) as pilot:
        assert app.set_dbt_enabled(True)
        app._dispatch_command("dbt-target")
        await pilot.pause()
        assert app.screen is app.screen_stack[0]
        assert "project home" in str(app.query_one("#status", Static).content).lower()


@async_test
async def test_once_run_does_not_abort_when_workspace_target_refresh_completes(checkout, monkeypatch):
    calls = []

    async def nodes(plan, *, complete=False):
        calls.append(("list", plan.target.name))
        return ("model.demo.orders",), 1

    async def execute(plan, progress=None, *, node_progress=None):
        calls.append((plan.verb, plan.target.name))
        return DbtRunResult(0)

    monkeypatch.setattr(DbtRun, "list_nodes", nodes)
    monkeypatch.setattr(DbtRun, "execute", execute)
    app = DataPugApp(Session(dbt_root=checkout))
    async with app.run_test(size=(150, 50)) as pilot:
        await settle(app, pilot)
        staging = app.session.dbt_target_settings(str(checkout)).profile(checkout, {"profile": "analytics"})
        assert staging is not None
        once_target = staging.select("staging")
        # Simulate an in-flight destination refresh when launching a one-off selection.
        app._set_dbt_destination(None, resolved=False)
        app.action_dbt_selection(once=once_target)
        await pilot.pause()
        form = app.runs_panel.query_one(DbtRunOptionsForm)
        form.query_one("#dbt-run-options-select", Input).value = "orders"
        assert await pilot.click("#dbt-run-options-preview")
        await settle(app, pilot)
        assert form.reviewed and form.reviewed.target == once_target
        assert await pilot.click("#dbt-run-options-run")
        # Resolve workspace destination while the one-off run is active/completing.
        dev_target = staging.select("dev")
        app._set_dbt_destination(dev_target, link_postgres=True, resolved=True)
        await settle(app, pilot)
        assert calls == [("list", "staging"), ("build", "staging")]
        assert app.runs.records[0].status == "success"
        assert app.runs.can_repeat(app.runs.records[0].id)


@async_test
async def test_publish_persists_profile_source_atomically_and_accepts_aliased_home(checkout, pg_logins, monkeypatch):
    monkeypatch.setenv("DBT_ENV_SECRET_DEV_PASS", "dev-pass")
    session = Session(dbt_root=checkout)
    app = DataPugApp(session)
    async with app.run_test(size=(130, 46)) as pilot:
        await settle(app, pilot)
        # Even if select_source cannot switch immediately after save, sources[key] must be durable.
        monkeypatch.setattr(app, "select_source", Mock(return_value=False))
        await pilot.press("ctrl+enter")
        assert await pilot.click("#dest-from-target")
        assert await pilot.click("#profile-connect")
        await settle(app, pilot)
    reopened = Session()
    pg_choices = reopened.project_postgres_choices()
    assert len(pg_choices) == 1
    dev_key = next(iter(pg_choices))
    # Store a non-canonical alias for the same checkout on dev_key; linking must still treat it as the same project.
    alias = str(checkout.parent / "different" / ".." / checkout.name)
    states = dict(reopened.workspace["source_workspaces"])
    states[dev_key] = {**states[dev_key], "dbt_project_dir": alias}
    reopened.save_workspace(source_workspaces=states)
    app2 = DataPugApp(Session(dbt_root=checkout))
    async with app2.run_test(size=(130, 46)) as pilot:
        await settle(app2, pilot)
        await pilot.press("ctrl+enter")
        assert app2.screen.query_one("#project-postgres", Select).value == dev_key
        assert await pilot.click("#dest-open")
        await pilot.pause()
        assert isinstance(app2.screen, ProfileLogin)
        assert await pilot.click("#profile-connect")
        await settle(app2, pilot)
        assert app2.session.source_key() == dev_key and app2.session.source_connected()


@async_test
async def test_failed_switch_keeps_native_session_and_last_saved_target(checkout, monkeypatch, parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(120, 42)) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(checkout))
        await settle(app, pilot)
        app.editor.load_text("select count(*) from data")
        await pilot.press("alt+e", "end")
        with monkeypatch.context() as failure:
            failure.setattr(session, "flush_workspace", Mock(side_effect=ValueError("storage unavailable")))
            await pilot.press("enter")
            await settle(app, pilot)
        assert selected_name(app) == "dev" and not session.dbt_target_settings(str(checkout)).override
        assert app.set_dbt_enabled(False)
        app.editor.focus()
        await pilot.press("ctrl+enter")
        await settle(app, pilot)
        assert app._main_outcome is not None and app._main_outcome.rows == [[3]]
        assert not session.dbt_enabled and not app.runs.records
        assert not Session().dbt_target_settings(str(checkout)).override


@pytest.mark.postgres
@async_test
async def test_profile_login_runs_native_sql_without_dbt_build(tmp_path, developer_database):
    _, _, profiles = developer_database
    home = project(tmp_path, extra={"profile": "analytics"})
    put(profiles, "profiles.yml", """analytics:
  target: dev
  outputs:
    dev:
      type: postgres
      host: "{{ env_var('DBT_PG_HOST') }}"
      port: "{{ env_var('DBT_PG_PORT') | int }}"
      dbname: "{{ env_var('DBT_PG_DATABASE') }}"
      user: "{{ env_var('DBT_PG_USER') }}"
      schema: "{{ env_var('DBT_PG_SCHEMA') }}"
      sslmode: "{{ env_var('DBT_PG_SSLMODE') }}"
      password: "{{ env_var('DBT_ENV_SECRET_PG_PASSWORD') }}"
""")
    app = DataPugApp(Session(dbt_root=home))
    async with app.run_test(size=(130, 46)) as pilot:
        await settle(app, pilot)
        await pilot.press("ctrl+enter")
        assert await pilot.click("#dest-from-target") and await pilot.click("#profile-connect")
        await settle(app, pilot)
        assert app.session.source_connected()
        try:
            assert app.set_dbt_enabled(False)
            app.editor.load_text("select current_user, current_schema()")
            app.editor.focus()
            await pilot.press("ctrl+enter")
            await settle(app, pilot)
            assert app._main_outcome is not None
            assert app._main_outcome.rows == [[os.environ["DBT_PG_USER"], os.environ["DBT_PG_SCHEMA"]]]
            assert not app.runs.records and not (home / "target").exists()
        finally:
            close_source(app.session.source)
