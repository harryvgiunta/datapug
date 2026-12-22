"""Private PostgreSQL profiles: consumer behavior, publication boundaries and Project Home."""
from __future__ import annotations

import asyncio
import os
import socket
import stat
from dataclasses import replace

import pytest
import yaml
from textual.widgets import Button, Input, Select, Static

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_profiles import DbtTargetSettings, postgres_connection, postgres_password_hint
from datapug_dbt.dbt_run import prepare_dbt_run
from datapug.engine import DataSource
from datapug_dbt.managed_profile import ManagedProfile, PostgresConnection
from datapug.source_keys import profile_key
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DBTScreen, DbtRunScreen
from datapug.tui.session import Session


def project(tmp_path, folder="checkout", profile="analytics"):
    root = tmp_path / folder
    (root / "models").mkdir(parents=True)
    (root / "dbt_project.yml").write_text(yaml.safe_dump({"name": "warehouse", "profile": profile}), encoding="utf-8")
    return DbtFiles(root)


def native(**changes):
    return {"kind": "postgres-live", "host": "db.internal", "port": "5433", "database": "reports",
            "user": "dbt_user", "schema": "public", "sslmode": "verify-full", "display": "Data team", **changes}


def create(review, storage, *, connection=None, **changes):
    fields = {"target": "dev", "schema": "build_alice", "threads": "4", "password_env": "DBT_ENV_SECRET_DEV"}
    return review.create(storage, PostgresConnection.from_template(connection or native()), **{**fields, **changes})


def test_private_outputs_round_trip_through_native_and_dbt_consumers(tmp_path, monkeypatch):
    home = project(tmp_path)
    storage = tmp_path / "state/memory.json"
    custom = home.root / "profiles.yml"
    custom.write_bytes(b"# owned by user\n")
    monkeypatch.setenv("DBT_ENV_SECRET_DEV", "not-for-export")
    review = ManagedProfile.review(home, storage)
    path = review.path
    assert path.name == "profiles.yml" and path.parent.parent == storage.parent / "profiles"
    assert not path.is_relative_to(home.root) and not storage.parent.exists()
    assert ManagedProfile.review(project(tmp_path, "another"), storage).path != path
    settings = create(review, storage, connection=native(password="not-for-export", display="not-for-export"))
    original = yaml.safe_load(path.read_bytes())["analytics"]
    assert "not-for-export" not in path.read_text()
    assert original["outputs"]["dev"] == {
        "type": "postgres", "host": "db.internal", "port": 5433, "user": "dbt_user", "dbname": "reports",
        "schema": "build_alice", "sslmode": "verify-full", "threads": 4, "password": "{{ env_var('DBT_ENV_SECRET_DEV') }}",
    }
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    first = settings.resolve(home.root, home.config)
    assert first is not None and postgres_password_hint(first) == "env var DBT_ENV_SECRET_DEV"
    another = ManagedProfile.review(home, storage)
    staging = create(another, storage, connection=native(host="stage.internal", user="stage", database="on"),
                     target="stage", schema="transform", password_env="DBT_ENV_SECRET_STAGE")
    data = yaml.safe_load(path.read_bytes())["analytics"]
    assert data["target"] == "dev" and data["outputs"]["dev"] == original["outputs"]["dev"]
    refreshed = settings.resolve(home.root, home.config)
    assert refreshed and refreshed.protection_key == first.protection_key
    assert postgres_connection(refreshed, {})["host"] == "db.internal"
    second = staging.resolve(home.root, home.config)
    assert second and postgres_connection(second, {}) == {
        "host": "stage.internal", "port": "5433", "database": "on", "schema": "transform", "user": "stage",
        "sslmode": "verify-full",
    }
    assert postgres_password_hint(second) == "env var DBT_ENV_SECRET_STAGE"
    assert custom.read_bytes() == b"# owned by user\n"


@pytest.mark.parametrize("connection", [
    {"kind": "d1-live"}, {"host": "{{ evil() }}"}, {"host": "x,y"}, {"port": "65536"}, {"port": True},
    {"database": "host=example password=injected"}, {"database": "postgres://x:y@db"}, {"user": "{% set x=1 %}"},
    {"sslmode": "require\nuser: someone"}, {"user": "a\x00b"},
])
def test_unsafe_native_fields_are_not_echoed(connection):
    with pytest.raises(DbtError) as caught:
        PostgresConnection.from_template(native(**connection))
    assert "injected" not in str(caught.value)


@pytest.mark.parametrize("fields", [
    {"target": "../outside"}, {"target": "NUL"}, {"target": "a."}, {"target": "{{ env_var('HOME') }}"},
    {"schema": "information_schema"}, {"schema": "pg_catalog"}, {"schema": "foo;drop"}, {"schema": ""},
    {"threads": "0"}, {"threads": "65"}, {"threads": "1.5"}, {"password_env": "PGPASSWORD"},
    {"password_env": "DBT_ENV_SECRET_"}, {"password_env": "DBT_ENV_SECRET_A') }} {{ evil() }}"},
])
def test_invalid_review_creates_nothing(tmp_path, fields):
    storage = tmp_path / "data/memory.json"
    review = ManagedProfile.review(project(tmp_path), storage)
    with pytest.raises(DbtError):
        create(review, storage, **fields)
    assert not storage.parent.exists()


@pytest.mark.parametrize("name", [None, "", "../escape", "{{ env_var('MY_PROFILE') }}", "config"])
def test_requires_a_literal_project_profile(tmp_path, name):
    with pytest.raises(DbtError):
        ManagedProfile.review(project(tmp_path, profile=name), tmp_path / "memory.json")


def test_refuse_occupied_stale_and_edited_files(tmp_path):
    home = project(tmp_path)
    storage = tmp_path / "memory.json"
    first = ManagedProfile.review(home, storage)
    path = first.path
    path.parent.mkdir(parents=True, mode=0o700)
    external = b"analytics: {outputs: {dev: {password: must-not-be-echoed}}}\n"
    path.write_bytes(external)
    with pytest.raises(DbtError) as caught:
        create(first, storage)
    assert "must-not-be-echoed" not in str(caught.value) and path.read_bytes() == external
    path.unlink()
    create(first, storage)
    second = ManagedProfile.review(home, storage)
    before = path.read_bytes()
    for review, target in ((first, "new"), (second, "DEV"), (second, "dev")):
        with pytest.raises(DbtError):
            create(review, storage, target=target)
        assert path.read_bytes() == before
    for edit in (before + b"# reserved\n", before.replace(b"db.internal", b"elsewhere")):
        path.write_bytes(edit)
        with pytest.raises(DbtError):
            create(second, storage, target="qa")
        with pytest.raises(DbtError):
            ManagedProfile.review(home, storage)
        assert path.read_bytes() == edit
    path.write_bytes(before)
    (home.root / "dbt_project.yml").write_text("name: changed\nprofile: analytics\n")
    with pytest.raises(DbtError):
        create(second, storage, target="qa")
    assert path.read_bytes() == before


def test_refuse_project_storage_traversal_and_hardlinks(tmp_path):
    home = project(tmp_path)
    for storage in (home.root / "private/memory.json", tmp_path / "scratch/../memory.json"):
        with pytest.raises(DbtError):
            ManagedProfile.review(home, storage)
    storage = tmp_path / "state/memory.json"
    review = ManagedProfile.review(home, storage)
    review.path.parent.mkdir(mode=0o700, parents=True)
    victim = tmp_path / "other.yml"
    victim.write_bytes(b"user data")
    os.link(victim, review.path)
    with pytest.raises(DbtError):
        create(review, storage)
    assert victim.read_bytes() == b"user data"


def test_refuse_link_inserted_after_review(tmp_path):
    home = project(tmp_path)
    storage = tmp_path / "state/memory.json"
    review = ManagedProfile.review(home, storage)
    storage.parent.mkdir()
    try:
        (storage.parent / "profiles").symlink_to(home.root, target_is_directory=True)
    except OSError:
        pytest.skip("Creating directory links is unavailable")
    with pytest.raises(DbtError):
        create(review, storage)
    assert not (home.root / review.path.parent.name).exists()


def test_project_home_review_cancel_and_save_uses_public_fields_only(tmp_path, credential_backend, monkeypatch):
    home = project(tmp_path)
    # Start offline without a reconnect request. Remember the login only after mount.
    connection = native()
    key = profile_key(connection)
    source = DataSource(key, "Team", "", "disconnected", "postgres", connection_key=key, workspace_key=key)
    session = Session({key: source}, data_dir=tmp_path / "storage")
    app = DataPugApp(session)
    secret = "keyring-sentinel-not-for-dbt"
    monkeypatch.delenv("DBT_ENV_SECRET_QA", raising=False)

    async def scenario():
        async with app.run_test(size=(130, 46)) as pilot:
            await pilot.pause()
            session.remember_postgres({**connection, "password": secret})
            assert secret in credential_backend.values.values()
            assert not session.dbt_enabled
            assert app.set_dbt_enabled(True)
            form = DBTScreen(app)
            app.push_screen(form)
            await pilot.pause()
            form.query_one("#dbt-project-dir", Input).value = str(home.root)
            form.query_one("#dbt-sources-path", Input).value = "models/catalog.yml"
            assert await pilot.click("#dbt-manage-profile")
            await pilot.pause()
            path = ManagedProfile.review(home, session.storage_path).path
            assert str(path) in str(app.screen.query_one("#dbt-managed-destination", Static).content)
            for widget in app.screen.query(Static):
                assert secret not in str(widget.content)
            assert all(secret not in field.value for field in app.screen.query(Input))
            await pilot.press("escape")
            assert app.screen is form and not session.dbt_project_dir and not path.parent.parent.exists()
            assert await pilot.click("#dbt-manage-profile")
            await pilot.pause()
            review = app.screen
            review.query_one("#dbt-managed-target", Input).value = "qa"
            review.query_one("#dbt-managed-schema", Input).value = "dbt_qa"
            review.query_one("#dbt-managed-threads", Input).value = "3"
            variable = review.query_one("#dbt-managed-env", Input)
            assert variable.value.startswith("DBT_ENV_SECRET_") and "QA" in variable.value
            variable.value = "PGPASSWORD"
            assert await pilot.click("#dbt-managed-save")
            assert app.screen is review and not path.exists() and not session.dbt_project_dir
            variable.value = "DBT_ENV_SECRET_QA"
            assert await pilot.click("#dbt-managed-save")
            await pilot.pause()
            assert app.screen not in (form, review)
            assert session.dbt_project_dir == str(home.root) and session.dbt_sources_path == "models/catalog.yml"
            settings = session.dbt_target_settings(str(home.root))
            assert settings == DbtTargetSettings(str(path.parent), "qa")
            target = settings.resolve(home.root, home.config)
            assert target and session.dbt_link(str(home.root), target.protection_key) == key
            assert session.source_key() == key and os.environ.get("DBT_ENV_SECRET_QA") is None
            output = yaml.safe_load(path.read_bytes())["analytics"]["outputs"]["qa"]
            assert (output["threads"], output["schema"], output["password"]) == (3, "dbt_qa", "{{ env_var('DBT_ENV_SECRET_QA') }}")
            assert secret not in path.read_text() and secret not in session.storage_path.read_text()
            assert not (home.root / "profiles.yml").exists()

    asyncio.run(scenario())


def test_debug_uses_only_approved_paired_login_for_missing_variable(tmp_path, monkeypatch):
    home = project(tmp_path, profile="yoolo")
    (home.root / "dbt_project.yml").write_text(
        "name: yoolo\nversion: 1.0.0\nconfig-version: 2\nprofile: yoolo\nmodel-paths: [models]\n"
        "test-paths: [tests]\nclean-targets: [target, dbt_packages]\nmodels:\n  yoolo:\n    marts:\n      +materialized: table\n"
    )
    (home.root / "models/report.sql").write_text("select 1 as id\n")
    variable, secret = "DBT_ENV_SECRET_PG_DEV_PASSWORD", "paired-only-%+$-private"
    monkeypatch.delenv(variable, raising=False)
    for key in tuple(os.environ):
        if key.startswith("PG"):
            monkeypatch.delenv(key)

    async def scenario(port):
        connection = native(host="127.0.0.1", port=str(port), user="datapug", database="yolo_auto", sslmode="disable")
        key = profile_key(connection)
        source = DataSource(key, "Dev", "", "disconnected", "postgres", connection_key=key, workspace_key=key)
        session = Session({key: source}, data_dir=tmp_path / "state")
        app = DataPugApp(session)
        async with app.run_test(size=(130, 46)) as pilot:
            await pilot.pause()
            session.remember_postgres({**connection, "password": secret})
            assert app.set_dbt_enabled(True)
            form = DBTScreen(app)
            app.push_screen(form)
            await pilot.pause()
            form.query_one("#dbt-project-dir", Input).value = str(home.root)
            assert await pilot.click("#dbt-manage-profile")
            await pilot.pause()
            assert await pilot.click("#dbt-managed-debug")
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, DbtRunScreen)
            assert variable in str(app.screen.query_one("#dbt-message", Static).content)
            assert not app.screen.query("#dbt-run-vars")
            await pilot.press("ctrl+shift+enter", "escape")
            assert app.screen is form
            assert variable in str(form.query_one("#dbt-profile-targets", Static).content)
            await pilot.press("escape")
            settings = session.dbt_target_settings(str(home.root))
            run = prepare_dbt_run(str(home.root), "", "", settings, "debug")
            assert run.target and run.target.schema == "dbt_dev"
            assert variable not in session.with_dbt_password(run)._env()
            assert not run.log_dir.exists()
            # Without a native grant, Core's generic "None is not of type string"
            # must identify the missing variable, not ask the user to edit the project.
            missing = await run.execute()
            assert missing.exit_code != 0 and variable in missing.message, missing.message
            await app.workers.wait_for_complete()
            app.action_dbt_debug()
            await pilot.pause()
            await app.workers.wait_for_complete()
            screen = app.screen
            assert isinstance(screen, DbtRunScreen)
            receipt = str(screen.query_one("#dbt-run-target", Static).content)
            assert receipt.count("yoolo / dev") == 1 and str(run.target.profiles_dir / "profiles.yml") in receipt
            assert variable in str(screen.query_one("#dbt-message", Static).content)
            assert await pilot.click("#dbt-run-start")
            async with asyncio.timeout(40):
                while str(screen.query_one("#dbt-run-dismiss", Button).label) != "Close":
                    await pilot.pause()
            # Real Core must get past profile validation to the closed loopback port.
            message = str(screen.query_one("#dbt-message", Static).content)
            assert "database" in message and "profiles.yml" not in message and "node(s)" not in message, message
            assert not screen.query_one("#dbt-run-fix-all").display and not screen.query_one("#dbt-investigate").display
            assert secret not in repr(screen._selection) and secret not in receipt + message
            await pilot.press("escape")
            plan = prepare_dbt_run(str(home.root), "", "", settings, "build", select="report")
            approved = session.with_dbt_password(plan)
            assert approved._env()[variable] == secret and variable not in os.environ
            assert await approved.list_nodes() == (("model.yoolo.report",), 1)
            assert secret not in repr(approved) + approved.selection_command() + session.storage_path.read_text()
            assert secret not in (run.target.profiles_dir / "profiles.yml").read_text()
            assert secret not in (run.log_dir / "dbt.log").read_text(encoding="utf-8")
            monkeypatch.setenv(variable, "shell-wins")
            assert approved._env()[variable] == "shell-wins"
            monkeypatch.delenv(variable)
            changed = replace(run, runtime=replace(run.runtime, argv=("another-dbt",)))
            assert variable not in session.with_dbt_password(changed)._env()
            with monkeypatch.context() as patch:
                patch.setenv("PGHOSTADDR", "127.0.0.2")
                with pytest.raises(DbtError, match="changed"):
                    approved._env()
            with monkeypatch.context() as patch:
                patch.setitem(session.postgres_profiles[0], "credentials_missing", True)
                with pytest.raises(DbtError, match="changed"):
                    approved._env()
            session.workspace["protected_dbt_outputs"][run.target.protection_key] = True
            with pytest.raises(DbtError, match="PROTECTED"):
                approved._env()
            del session.workspace["protected_dbt_outputs"][run.target.protection_key]
            path = run.target.profiles_dir / "profiles.yml"
            original = path.read_bytes()
            path.write_bytes(original + b"# edited\n")
            with pytest.raises(DbtError, match="changed"):
                approved._env()
            assert not session.can_share_dbt_password(prepare_dbt_run(str(home.root), "", "", settings, "debug"))

    # Reserve a local port without listening. Never test against a user's database.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        asyncio.run(scenario(reserved.getsockname()[1]))


def test_saved_home_restores_shared_fields_but_never_inherits_target(tmp_path, parquet_source, monkeypatch):
    home = project(tmp_path)
    other = project(tmp_path, "other")
    storage = tmp_path / "state/memory.json"
    settings = create(ManagedProfile.review(home, storage), storage)
    session = Session({parquet_source.id: parquet_source}, data_dir=storage.parent)
    app = DataPugApp(session)
    monkeypatch.setenv("DBT_ENGINE_TARGET", "dev")
    monkeypatch.setenv("DBT_ENGINE_PROFILES_DIR", str(tmp_path / "empty"))

    async def scenario():
        async with app.run_test(size=(125, 44)) as pilot:
            assert app.set_dbt_enabled(True)
            assert app.set_dbt_project_dir(str(home.root), target_settings=settings, sources_path="models/shared.yml")
            assert app.set_dbt_project_dir(str(other.root), sources_path="models/other.yml")
            form = DBTScreen(app)
            app.push_screen(form)
            await pilot.pause()
            assert not form.query("#dbt-manage-profile")
            target = form.query_one("#dbt-target-override", Input)
            profiles = form.query_one("#dbt-profiles-path", Input)
            runtime = form.query_one("#dbt-runtime-path", Input)
            sources = form.query_one("#dbt-sources-path", Input)
            target.value, runtime.value = "stale", "stale-runtime"
            form.query_one("#dbt-saved-project", Select).value = str(home.root)
            await pilot.pause()
            assert (profiles.value, sources.value) == (settings.profiles_path, "models/shared.yml")
            assert not runtime.value and not target.value
            assert await pilot.click("#dbt-list-targets")
            assert "DBT_ENGINE_TARGET" in str(form.query_one("#dbt-profile-targets", Static).content)
            target.value = "dev"
            form.query_one("#dbt-project-dir", Input).value = str(tmp_path / "unsaved")
            assert not any(field.value for field in (target, profiles, runtime, sources))
            # Re-selecting the already-entered saved project must still restore its shared paths,
            # and invalid path bytes must not crash the watcher.
            form.query_one("#dbt-project-dir", Input).value = str(home.root)
            sources.value = "models/dirty.yml"
            form.query_one("#dbt-saved-project", Select).value = str(home.root)
            await pilot.pause()
            assert sources.value == "models/shared.yml"
            form.query_one("#dbt-project-dir", Input).value = "bad\x00path"
            assert not any(field.value for field in (target, profiles, runtime, sources))
            await pilot.press("escape")
            assert session.dbt_project_dir == str(other.root) and session.dbt_sources_path == "models/other.yml"

    asyncio.run(scenario())


def test_settings_workspace_opens_profile_maker_for_postgres_only(tmp_path, parquet_source):
    from textual.widgets import OptionList
    from datapug_dbt.tui.dbt import _ManagedProfileScreen
    from datapug.tui.settings import SettingsScreen

    home = project(tmp_path)
    connection = native()
    key = profile_key(connection)
    pg_source = DataSource(key, "Team", "", "disconnected", "postgres", connection_key=key, workspace_key=key)
    session = Session({key: pg_source, parquet_source.id: parquet_source}, data_dir=tmp_path / "storage")
    app = DataPugApp(session)

    async def scenario():
        async with app.run_test(size=(130, 46)) as pilot:
            await pilot.pause()
            session.remember_postgres({**connection, "password": "secret"})
            # Disabled dbt hides the profile maker row in Settings.
            settings = SettingsScreen(app, menu="workspace")
            app.push_screen(settings)
            await pilot.pause()
            assert all(row.action != "dbt-manage-profile" for row in settings.rows)
            await pilot.press("escape", "escape")

            # Enabled dbt + configured Project Home on PostgreSQL launches _ManagedProfileScreen directly from Settings.
            assert app.set_dbt_enabled(True)
            assert app.set_dbt_project_dir(str(home.root))
            settings = SettingsScreen(app, menu="workspace")
            app.push_screen(settings)
            await pilot.pause()
            idx = next(i for i, row in enumerate(settings.rows) if row.action == "dbt-manage-profile")
            menu = settings.query_one("#settings-menu", OptionList)
            menu.highlighted = idx
            menu.focus()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            assert isinstance(app.screen, _ManagedProfileScreen)
            app.screen.query_one("#dbt-managed-target", Input).value = "dev"
            app.screen.query_one("#dbt-managed-schema", Input).value = "dbt_dev"
            app.screen.query_one("#dbt-managed-env", Input).value = "DBT_ENV_SECRET_DEV"
            assert await pilot.click("#dbt-managed-save")
            await pilot.pause()
            assert app.screen is settings
            assert session.dbt_target_settings(str(home.root)).override == "dev"
            await pilot.press("escape", "escape")

            # Non-PostgreSQL workspace shows the row with guidance and refuses without opening a modal.
            assert app.select_source(parquet_source.id)
            assert app.set_dbt_enabled(True)
            settings = SettingsScreen(app, menu="workspace")
            app.push_screen(settings)
            await pilot.pause()
            idx = next(i for i, row in enumerate(settings.rows) if row.action == "dbt-manage-profile")
            assert "PostgreSQL" in settings.rows[idx].detail
            menu = settings.query_one("#settings-menu", OptionList)
            menu.highlighted = idx
            menu.focus()
            await pilot.press("enter")
            await pilot.pause()
            assert app.screen is settings

    asyncio.run(scenario())
