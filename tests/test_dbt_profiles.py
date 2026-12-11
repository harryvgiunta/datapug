"""Tests for safe bounded PostgreSQL profile routing and diagnostics."""
from __future__ import annotations

from types import SimpleNamespace

import yaml

from datapug.dbt_profiles import DbtTargetSettings, diagnose_postgres_route, postgres_route, route_fingerprint
from datapug.engine import DataSource


def _write_profile(tmp_path, output: dict, *, profile_name: str = "team_analytics", target_name: str = "dev"):
    (tmp_path / "dbt_project.yml").write_text(
        f"name: {profile_name}\nprofile: {profile_name}\n",
        encoding="utf-8",
    )
    payload = {profile_name: {"target": target_name, "outputs": {target_name: output}}}
    (tmp_path / "profiles.yml").write_text(yaml.safe_dump(payload), encoding="utf-8")
    settings = DbtTargetSettings(str(tmp_path), target_name)
    target = settings.resolve(tmp_path, {"profile": profile_name})
    assert target is not None
    return target


def test_team_env_var_and_transport_options_verify_cleanly(tmp_path):
    output = {
        "type": "postgres",
        "host": "{{ env_var('PGHOST', 'localhost') }}",
        "port": "{{ env_var('PGPORT', 5432) | int }}",
        "user": "{{ env_var('PGUSER') }}",
        "password": "{{ env_var('PGPASSWORD') }}",
        "dbname": "{{ env_var('PGDATABASE') }}",
        "schema": "{{ env_var('DBT_SCHEMA', 'dbt_dev') }}",
        "sslmode": "{{ env_var('PGSSLMODE', 'require') }}",
        "sslrootcert": "/etc/ssl/certs/ca.pem",
        "application_name": "dbt_local",
        "keepalives": 1,
        "keepalives_idle": 60,
        "keepalives_interval": 10,
        "keepalives_count": 5,
        "threads": 4,
    }
    target = _write_profile(tmp_path, output)
    env = {
        "PGUSER": "alice",
        "PGDATABASE": "analytics",
        "PGPASSWORD": "super-secret-value-never-read",
    }

    route = postgres_route(target, env)
    assert route is not None
    assert (route.host, route.port, route.database, route.user, route.schema, route.sslmode) == (
        "localhost", "5432", "analytics", "alice", "dbt_dev", "require",
    )
    assert "super-secret-value-never-read" not in repr(route)

    # Changing PGHOST overrides the default immediately.
    route2 = postgres_route(target, {**env, "PGHOST": "db.internal", "PGPORT": "5433", "DBT_SCHEMA": "dbt_alice"})
    assert route2 is not None
    assert (route2.host, route2.port, route2.schema) == ("db.internal", "5433", "dbt_alice")


def test_diagnose_postgres_route_reports_missing_env_vars_unsupported_keys_and_native_mismatch(tmp_path):
    # 1. Missing required env vars reports exact variable names + .env note.
    target = _write_profile(
        tmp_path,
        {
            "type": "postgres",
            "host": "{{ env_var('TEAM_PG_HOST') }}",
            "port": 5432,
            "user": "alice",
            "password": "{{ env_var('TEAM_PG_PASSWORD') }}",
            "dbname": "analytics",
            "schema": "{{ env_var('TEAM_DBT_SCHEMA') }}",
        },
    )
    diag = diagnose_postgres_route(target, {})
    assert diag.route is None
    assert diag.missing_env_vars == ("TEAM_PG_HOST", "TEAM_DBT_SCHEMA")
    assert ".env" in diag.reason

    # 2. Native connection match vs mismatch diagnosis.
    env = {"TEAM_PG_HOST": "localhost", "TEAM_DBT_SCHEMA": "dbt_alice"}
    conn_match = SimpleNamespace(info=SimpleNamespace(host="localhost", port=5432, dbname="analytics", user="alice"), closed=False)
    src_match = DataSource("pg", "pg", "", "postgres-live", "postgres", con=conn_match, default_schema="dbt_alice")
    ok_diag = diagnose_postgres_route(target, env, source=src_match)
    assert ok_diag.route is not None and ok_diag.matches_native is True and ok_diag.native_mismatch == ""

    src_diff = DataSource("pg", "pg", "", "postgres-live", "postgres", con=conn_match, default_schema="public")
    diff_diag = diagnose_postgres_route(target, env, source=src_diff)
    assert diff_diag.route is not None and diff_diag.matches_native is False
    assert "schema" in diff_diag.native_mismatch

    # 3. Security-sensitive keys (`role`, `search_path`) and secret env vars in routing fields stay refused.
    for bad_key, bad_val in (
        ("role", "analytics_admin"),
        ("search_path", "other_schema"),
        ("dbname", "{{ env_var('MY_SECRET_TOKEN') }}"),
        ("host", "{{ env_var('PGHOST') }}.internal"),
        ("schema", "{{ env_var('DBT_SCHEMA') | lower }}"),
        ("password", "{{ run_query('select 1') }}"),
    ):
        base = {
            "type": "postgres",
            "host": "localhost",
            "port": 5432,
            "user": "alice",
            "password": "",
            "dbname": "analytics",
            "schema": "public",
        }
        base[bad_key] = bad_val
        t = _write_profile(tmp_path, base)
        d = diagnose_postgres_route(t, {"MY_SECRET_TOKEN": "oops", "PGHOST": "db", "DBT_SCHEMA": "DEV"})
        assert d.route is None, f"Expected refusal for {bad_key}={bad_val!r}"
        assert d.reason


def test_tui_dbt_screen_check_setup_diagnostics_and_run_debug_button(tmp_path, monkeypatch):
    import asyncio
    from textual.widgets import Button, Input, Static
    from datapug.tui.app import DataPugApp
    from datapug.tui.dbt import DBTScreen, DbtRunScreen
    from datapug.tui.session import Session

    root = tmp_path / "proj"
    (root / "models").mkdir(parents=True)
    _write_profile(
        root,
        {
            "type": "postgres",
            "host": "{{ env_var('TEAM_CHECK_HOST') }}",
            "port": 5432,
            "user": "alice",
            "password": "{{ env_var('TEAM_CHECK_PASS') }}",
            "dbname": "analytics",
            "schema": "dbt_alice",
        },
        profile_name="team_demo",
        target_name="dev",
    )
    monkeypatch.delenv("TEAM_CHECK_HOST", raising=False)

    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
        async with app.run_test(size=(130, 44)) as pilot:
            app.push_screen(DBTScreen(app))
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, DBTScreen)
            assert "Ctrl+Enter" in str(screen.query_one("#dbt-mode-hint", Static).content)

            # Check Setup reports exact profiles.yml path AND missing env var + .env hint.
            assert await pilot.click("#dbt-list-targets")
            await pilot.pause()
            profile_text = str(screen.query_one("#dbt-profile-targets", Static).content)
            route_text = str(screen.query_one("#dbt-route-status", Static).content)
            assert "profiles.yml" in profile_text
            assert "TEAM_CHECK_HOST" in route_text and ".env" in route_text

            # Once env var is present, Check Setup reports verified dbt route + native connection status.
            monkeypatch.setenv("TEAM_CHECK_HOST", "localhost")
            assert await pilot.click("#dbt-list-targets")
            await pilot.pause()
            route_text2 = str(screen.query_one("#dbt-route-status", Static).content)
            assert "localhost:5432/analytics.dbt_alice" in route_text2

            # Clicking Run dbt debug… opens guarded DbtRunScreen without auto-running.
            assert await pilot.click("#dbt-run-debug")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, DbtRunScreen)
            assert not app.screen.query_one("#dbt-run-start", Button).disabled
            assert "without building models" in str(app.screen.query_one("#dbt-message", Static).content)
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, DBTScreen)
            await pilot.press("escape")

    asyncio.run(scenario())


def test_empty_env_var_refuses_instead_of_falling_back_to_default(tmp_path):
    output = {
        "type": "postgres",
        "host": "{{ env_var('TEAM_EMPTY_HOST', 'localhost') }}",
        "port": "{{ env_var('TEAM_EMPTY_PORT', 5432) | int }}",
        "user": "alice",
        "password": "",
        "dbname": "analytics",
        "schema": "{{ env_var('TEAM_EMPTY_SCHEMA', 'dbt_dev') }}",
        "sslmode": "{{ env_var('TEAM_EMPTY_SSL', 'require') }}",
    }
    target = _write_profile(tmp_path, output)

    # Absent env vars cleanly use the declared defaults.
    baseline = postgres_route(target, {})
    assert baseline is not None
    assert (baseline.host, baseline.port, baseline.schema, baseline.sslmode) == (
        "localhost", "5432", "dbt_dev", "require",
    )

    # Present-but-empty env vars must NOT fall back to defaults (matching dbt Core).
    for var in ("TEAM_EMPTY_HOST", "TEAM_EMPTY_PORT", "TEAM_EMPTY_SCHEMA", "TEAM_EMPTY_SSL"):
        diag = diagnose_postgres_route(target, {var: ""})
        assert diag.route is None
        assert var in diag.missing_env_vars
        assert "empty string" in diag.reason.lower()


def test_windows_env_casing_matches_plain_dict_and_os_environ_and_route_fingerprint(tmp_path, monkeypatch):
    import datapug.dbt_profiles as dbt_profiles

    output = {
        "type": "postgres",
        "host": "{{ env_var('team_mixed_host', 'localhost') }}",
        "port": 5432,
        "user": "{{ env_var('Team_Mixed_User') }}",
        "password": "",
        "dbname": "analytics",
        "schema": "dbt_dev",
    }
    target = _write_profile(tmp_path, output)

    monkeypatch.setattr(dbt_profiles.os, "name", "nt")
    # Plain dict with uppercased keys (like dict(os.environ) on Windows) must match lowercase env_var().
    route_upper = postgres_route(target, {"TEAM_MIXED_HOST": "db.internal", "TEAM_MIXED_USER": "alice"})
    route_exact = postgres_route(target, {"team_mixed_host": "db.internal", "Team_Mixed_User": "alice"})
    assert route_upper is not None and route_exact is not None
    assert route_upper == route_exact
    assert (route_upper.host, route_upper.user) == ("db.internal", "alice")

    # Blocked libpq overrides must also be caught case-insensitively on Windows.
    blocked = diagnose_postgres_route(
        target,
        {"TEAM_MIXED_HOST": "db.internal", "TEAM_MIXED_USER": "alice", "pghostaddr": "10.0.0.5"},
    )
    assert blocked.route is None
    assert "PGHOSTADDR" in blocked.reason

    # route_fingerprint is deterministic, non-secret (64 hex chars), and changes when route changes.
    fp1 = route_fingerprint(target, route_upper)
    fp2 = route_fingerprint(target, route_exact)
    assert fp1 == fp2 and len(fp1) == 64
    assert "db.internal" not in fp1 and "alice" not in fp1
    route_other = postgres_route(target, {"TEAM_MIXED_HOST": "prod.internal", "TEAM_MIXED_USER": "alice"})
    assert route_other is not None
    assert route_fingerprint(target, route_other) != fp1

