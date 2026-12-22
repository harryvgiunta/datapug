"""Tests for safe bounded PostgreSQL profile routing and diagnostics."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_profiles import (
    DbtTargetSettings, diagnose_postgres_route, postgres_connection, postgres_password, postgres_password_hint,
    postgres_profile_output, postgres_route, route_fingerprint, verify_postgres_route,
)
from datapug.engine import DataSource
from datapug.source_keys import POSTGRES_FIELDS, profile_key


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
    from datapug_dbt.tui.dbt import DBTScreen, DbtRunScreen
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
    import datapug_dbt.dbt_profiles as dbt_profiles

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


_PG = {"type": "postgres", "host": "localhost", "user": "alice", "dbname": "analytics", "schema": "reporting"}


def test_native_connection_is_public_and_password_rotation_does_not_rekey(tmp_path):
    target = _write_profile(tmp_path, postgres_profile_output("warehouse"))
    env = {"DBT_PG_HOST": "db.internal", "DBT_PG_DATABASE": "analytics", "DBT_PG_USER": "alice",
           "DBT_PG_SSLMODE": "verify-full"}
    expected = {"host": "db.internal", "port": "5432", "database": "analytics", "user": "alice",
                "schema": "dbt_warehouse", "sslmode": "verify-full"}
    public = postgres_connection(target, env)
    assert public == expected and set(public) == set(POSTGRES_FIELDS)
    assert "DBT_ENV_SECRET_PG_PASSWORD" in postgres_password_hint(target)
    with pytest.raises(DbtError, match="DBT_ENV_SECRET_PG_PASSWORD"):
        postgres_password(target, env)
    for password in ("  one  ", "two+%#"):
        env["DBT_ENV_SECRET_PG_PASSWORD"] = password
        assert postgres_password(target, env) == password
        assert profile_key(postgres_connection(target, env)) == profile_key(expected)
    for key, value in (("HOST", "other"), ("PORT", "5433"), ("DATABASE", "other"),
                       ("USER", "bob"), ("SCHEMA", "other"), ("SSLMODE", "require")):
        changed = postgres_connection(target, {**env, f"DBT_PG_{key}": value})
        assert profile_key(changed) != profile_key(public)


def test_literal_pass_alias_and_database_alias_never_enter_public_credentials(tmp_path):
    output = dict(_PG, **{"pass": "literal-private-text"})
    output["database"] = output.pop("dbname")
    target = _write_profile(tmp_path, output)
    public = postgres_connection(target, {})
    assert public == {"host": "localhost", "user": "alice", "database": "analytics", "port": "5432",
                      "schema": "reporting", "sslmode": "prefer"}
    hint = postgres_password_hint(target)
    assert "literal" in hint and "literal-private-text" not in repr((hint, public, target, profile_key(public)))
    assert postgres_password(target, {"PGPASSWORD": "unrelated"}) == "literal-private-text"


@pytest.mark.parametrize("auth", [None, "", 1234, "{{ env_var('AUTH') | trim }}", "prefix{{ env_var('AUTH') }}",
                                  "{{ malicious('hidden-value') }}", "{% set x = 'hidden-value' %}", "hidden-value\0"])
def test_manual_password_keeps_public_destination_but_never_relaxes_verification(tmp_path, auth):
    target = _write_profile(tmp_path, _PG if auth is None else dict(_PG, password=auth))
    assert postgres_connection(target, {})["database"] == "analytics"
    hint = postgres_password_hint(target)
    with pytest.raises(DbtError) as err:
        postgres_password(target, {"PGPASSWORD": "hidden-value", "AUTH": "hidden-value"})
    diag = diagnose_postgres_route(target, {})
    assert "hidden-value" not in repr((hint, err.value, diag))
    if auth in (None, ""):
        assert "missing" in hint and diag.route is not None
    else:
        assert "unsupported" in hint and diag.route is None and postgres_route(target, {}) is None


def test_profile_discovery_never_exposes_password_alias_or_dsn_as_a_destination(tmp_path):
    (tmp_path / "profiles.yml").write_text(
        "team:\n  target: dev\n  outputs:\n    dev:\n      type: postgres\n"
        "      password: &auth hidden-value\n      dbname: *auth\n"
        "      host: postgres://user:hidden-value@host\n      schema: reporting\n      user: alice\n",
        encoding="utf-8",
    )
    profile = DbtTargetSettings(str(tmp_path)).profile(tmp_path, {"profile": "team"})
    assert profile
    target = profile.select("dev")
    with pytest.raises(DbtError) as err:
        postgres_connection(target, {})
    assert "hidden-value" not in repr((profile, target, target.destination, err.value))
    assert postgres_route(target, {}) is None


def test_password_env_default_is_private_and_present_empty_does_not_fall_back(tmp_path):
    target = _write_profile(tmp_path, {**_PG, "pass": "{{ env_var('CUSTOM_AUTH', 'hidden-default') }}"})
    assert postgres_password(target, {}) == "hidden-default"
    assert "hidden-default" not in repr((target, postgres_connection(target, {}), postgres_password_hint(target)))
    for value in ("", "hidden-default\0"):
        with pytest.raises(DbtError) as err:
            postgres_password(target, {"CUSTOM_AUTH": value})
        assert "hidden-default" not in str(err.value)


def test_windows_password_lookup_is_lazy_even_for_unmarked_shared_variables(tmp_path, monkeypatch):
    from collections.abc import Mapping
    import datapug_dbt.dbt_profiles as profiles

    class Guarded(Mapping):
        def __iter__(self):
            return iter(("CUSTOM_AUTH", "HOST_NAME"))

        def __len__(self):
            return 2

        def __getitem__(self, key):
            if key == "CUSTOM_AUTH":
                raise AssertionError("public inspection read a password")
            if key == "HOST_NAME":
                return "db.internal"
            raise KeyError(key)

    out = dict(_PG, host="{{ env_var('host_name') }}", password="{{ env_var('custom_auth') }}")
    target = _write_profile(tmp_path, out)
    with monkeypatch.context() as patch:
        patch.setattr(profiles.os, "name", "nt")
        assert postgres_connection(target, Guarded())["host"] == "db.internal"
        assert postgres_route(target, Guarded()) is not None
        assert postgres_password(target, {"CUSTOM_AUTH": "private"}) == "private"
    for variable in ("CUSTOM_AUTH", "TEAM_PASS", "PGPASSWORD", "DBT_ENV_SECRET_FOO", "TEAM_API_KEY"):
        target = _write_profile(tmp_path, dict(out, host="{{ env_var('" + variable + "', 'wrong') }}"))
        with pytest.raises(DbtError):
            postgres_connection(target, Guarded())
        assert postgres_route(target, Guarded()) is None


@pytest.mark.parametrize("change", [
    {"role": "hidden-value"}, {"search_path": "hidden-value"}, {"options": "hidden-value"},
    {"sslcert": "hidden-value"}, {"sslrootcert": "hidden-value"}, {"sslkey": "hidden-value"},
    {"sslcrl": "hidden-value"}, {"keepalives_idle": 1}, {"hidden-value": 1},
    {"database": "hidden-value"}, {"password": "hidden-value", "pass": "other"},
    {"host": "one,two"}, {"host": "postgres://hidden-value@host"}, {"host": " host"},
    {"host": "{{ env_var('HOST') }}.example"}, {"host": "{{ env_var('HOST', 'db\\x31') }}"},
    {"host": "{{ env_var('HOST', 'wrong') }} "}, {"user": "alice "}, {"user": "  "},
    {"port": "hidden-value"}, {"port": 0}, {"port": 65536}, {"port": True},
    {"dbname": "postgresql://hidden-value@db"}, {"dbname": "host=wrong"}, {"dbname": "db\n"},
    {"schema": "pg_catalog"}, {"schema": "Information_Schema"}, {"schema": " report"},
    {"sslmode": "hidden-value"}, {"threads": "{{ arbitrary('hidden-value') }}"}, {"type": "sqlite"},
])
def test_native_refuses_unsupported_or_lossy_destinations_without_echoing_values(tmp_path, change):
    target = _write_profile(tmp_path, {**_PG, **change})
    with pytest.raises(DbtError) as err:
        postgres_connection(target, {})
    assert "hidden-value" not in str(err.value)
    if "sslrootcert" in change:
        assert diagnose_postgres_route(target, {}).route is not None


@pytest.mark.parametrize("variable", ["PGHOSTADDR", "PGOPTIONS", "PGSERVICE", "PGSERVICEFILE", "PGSSLKEY",
                                      "PGSSLMODE", "PGPORT", "PGTARGETSESSIONATTRS"])
def test_native_never_inherits_conflicting_libpq_defaults(tmp_path, variable):
    target = _write_profile(tmp_path, _PG)
    with pytest.raises(DbtError) as err:
        postgres_connection(target, {variable: "hidden-value"})
    assert "hidden-value" not in str(err.value)


def test_env_routing_fallback_cannot_inject_or_mask_an_empty_destination(tmp_path):
    target = _write_profile(tmp_path, dict(_PG, host="{{ env_var('PGHOST', 'safe') }}",
                                          sslmode="{{ env_var('PGSSLMODE', 'require') }}"))
    assert postgres_connection(target, {})["host"] == "safe"
    assert postgres_connection(target, {"PGSSLMODE": "verify-ca"})["sslmode"] == "verify-ca"
    for host in ("", " ", "one,two", "{{ env_var('BAD') }}", "postgres://hidden-value@host"):
        with pytest.raises(DbtError):
            postgres_connection(target, {"PGHOST": host})


def test_readers_recheck_selected_revision_and_existing_receipts_detect_env_drift(tmp_path, monkeypatch):
    output = dict(_PG, host="{{ env_var('PROFILE_HOST') }}", password="original-private")
    target = _write_profile(tmp_path, output)
    route = postgres_route(target, {"PROFILE_HOST": "db.internal"})
    assert route is not None
    conn = SimpleNamespace(closed=False, info=SimpleNamespace(host="db.internal", port=5432, dbname="analytics", user="alice"))
    source = SimpleNamespace(kind="postgres-live", con=conn, default_schema="reporting")
    monkeypatch.setenv("PROFILE_HOST", "other.internal")
    with pytest.raises(DbtError, match="changed"):
        verify_postgres_route(target, route, source, conn)
    _write_profile(tmp_path, dict(output, password="replaced-private"))
    for reader in (postgres_password_hint, lambda t: postgres_connection(t, {"PROFILE_HOST": "db.internal"}),
                   lambda t: postgres_password(t, {})):
        with pytest.raises(DbtError, match="changed") as err:
            reader(target)
        assert "private" not in str(err.value)
    assert postgres_route(target, {"PROFILE_HOST": "db.internal"}) is None


def test_core_directory_and_target_precedence_are_independent_and_fail_closed(tmp_path, monkeypatch):
    for folder in ("engine", "legacy", "explicit"):
        directory = tmp_path / folder
        directory.mkdir()
        body = {"team": {"target": "dev", "outputs": {key: _PG for key in ("dev", "ci", "prod", "local")}}}
        (directory / "profiles.yml").write_text(yaml.safe_dump(body), encoding="utf-8")
    monkeypatch.setenv("DBT_PROFILES_DIR", "legacy")
    monkeypatch.setenv("DBT_ENGINE_PROFILES_DIR", "engine")
    monkeypatch.setenv("DBT_TARGET", "ci")
    monkeypatch.setenv("DBT_ENGINE_TARGET", "prod")
    settings = DbtTargetSettings()
    config = {"profile": "team"}
    profile = settings.profile(tmp_path, config)
    assert profile and profile.directory == (tmp_path / "engine").resolve() and profile.default == "dev"
    assert profile.select("").name == "prod" and profile.target_origin("") == "DBT_ENGINE_TARGET"
    assert profile.select("local").name == "local" and profile.target_origin("local") == "Workspace override"
    explicit = DbtTargetSettings("explicit/profiles.yml", "local").resolve(tmp_path, config)
    assert explicit and explicit.profiles_dir == (tmp_path / "explicit").resolve() and explicit.name == "local"
    monkeypatch.setenv("DBT_ENGINE_TARGET", "invalid-private-value")
    with pytest.raises(DbtError) as err:
        profile.select("")
    assert "invalid-private-value" not in str(err.value)
    monkeypatch.setenv("DBT_ENGINE_PROFILES_DIR", "missing")
    with pytest.raises(DbtError):
        settings.profile(tmp_path, config)
    monkeypatch.delenv("DBT_ENGINE_PROFILES_DIR")
    monkeypatch.setenv("DBT_ENGINE_TARGET", "")
    legacy = settings.profile(tmp_path, config)
    assert legacy and legacy.directory == (tmp_path / "legacy").resolve()
    assert legacy.select("").name == "ci" and legacy.target_origin("") == "DBT_TARGET"
    monkeypatch.delenv("DBT_TARGET")
    assert legacy.select("").name == "dev" and legacy.target_origin("") == "profiles.yml"


def test_profile_default_allows_only_standalone_non_secret_target_names(tmp_path, monkeypatch):
    monkeypatch.delenv("DBT_ENGINE_TARGET", raising=False)
    monkeypatch.delenv("DBT_TARGET", raising=False)
    monkeypatch.delenv("TEAM_OUTPUT", raising=False)
    settings = DbtTargetSettings(str(tmp_path))
    outputs = {"dev": dict(_PG, password="{{ env_var('CUSTOM_AUTH') }}"), "ci": _PG,
               "broken": {"password": "{{ env_var('SKIPPED_AUTH') }}"}}

    def load(expr="{{ env_var('TEAM_OUTPUT', 'dev') }}"):
        body = {"team": {"target": expr, "outputs": outputs}}
        (tmp_path / "profiles.yml").write_text(yaml.safe_dump(body), encoding="utf-8")
        profile = settings.profile(tmp_path, {"profile": "team"})
        assert profile
        return profile

    assert load().select("").name == "dev"
    monkeypatch.setenv("TEAM_OUTPUT", "ci")
    assert load().select("").name == "ci"
    for value in ("", "private-value", "../ci", "{{ 'ci' }}"):
        monkeypatch.setenv("TEAM_OUTPUT", value)
        profile = load()
        with pytest.raises(DbtError) as err:
            profile.select("")
        assert "private-value" not in repr((err.value, profile))
    for expr in ("{{ env_var('DBT_ENV_SECRET_X', 'ci') }}", "{{ env_var('CUSTOM_AUTH', 'ci') }}",
                 "{{ env_var('SKIPPED_AUTH', 'ci') }}", "{{ env_var('TEAM_OUTPUT') | lower }}", "{{ 'ci' }}"):
        profile = load(expr)
        with pytest.raises(DbtError):
            profile.select("")
        assert profile.select("dev").name == "dev"

