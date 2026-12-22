"""Create the optional Pagila project against a native PostgreSQL catalog."""
from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
import yaml
from psycopg import sql
from textual.widgets import Button, Checkbox, Input, Select, Static

from datapug.engine import add_postgres_source, close_source, refresh_source_schema
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_setup import DbtSetupScreen
from datapug.tui.session import Session
from datapug.tui.settings import AIProviderScreen
from tests.test_native_tui import async_test


@pytest.fixture
def film_source():
    dsn = os.environ.get("DATAPUG_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set DATAPUG_TEST_POSTGRES_DSN to an isolated PostgreSQL bootstrap database")
    # public.film is a fixed part of this preset; never borrow or change a pre-existing relation.
    database = "test_pagila_" + uuid4().hex
    name = sql.Identifier(database)
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(name))
        try:
            with psycopg.connect(dsn, dbname=database, autocommit=True) as db:
                db.execute("CREATE TABLE public.film (film_id integer PRIMARY KEY, title text, release_year integer, "
                           "rating text, length integer, rental_duration integer, rental_rate numeric(4,2))")
                db.execute("CREATE TABLE public.inventory (inventory_id integer PRIMARY KEY, film_id integer, "
                           "store_id integer)")
                db.execute("CREATE TABLE public.rental (rental_id integer PRIMARY KEY, inventory_id integer, "
                           "customer_id integer, staff_id integer, rental_date timestamptz, return_date timestamptz)")
                db.execute("CREATE TABLE public.staff (staff_id integer PRIMARY KEY, first_name text, "
                           "last_name text, store_id integer)")
                db.execute("CREATE TABLE public.payment (payment_id integer PRIMARY KEY, rental_id integer, "
                           "customer_id integer, payment_date timestamptz, amount numeric(5,2))")
                db.execute("CREATE TABLE public.customer (customer_id integer PRIMARY KEY, store_id integer, "
                           "address_id integer, first_name text, last_name text, create_date date)")
                db.execute("CREATE TABLE public.store (store_id integer PRIMARY KEY, manager_staff_id integer, "
                           "address_id integer)")
                db.execute("CREATE TABLE public.address (address_id integer PRIMARY KEY, district text, city_id integer)")
                db.execute("CREATE TABLE public.city (city_id integer PRIMARY KEY, city text, country_id integer)")
                db.execute("CREATE TABLE public.country (country_id integer PRIMARY KEY, country text)")
            params = psycopg.conninfo.conninfo_to_dict(dsn)
            source = add_postgres_source("pagila", host=admin.info.host, port=admin.info.port, database=database,
                                         user=admin.info.user, password=params.get("password", os.getenv("PGPASSWORD", "")),
                                         sslmode=params.get("sslmode", "prefer"))
            try:
                yield source
            finally:
                close_source(source)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(name))


async def open_preset(app, pilot):
    screen = DbtSetupScreen(app, example="postgres")
    app.push_screen(screen, app._dbt_setup_completed)
    await pilot.pause()
    assert app.screen is screen
    assert screen.query_one("#dbt-setup-directory", Input).has_focus
    return screen


async def click(screen, pilot, field):
    button = screen.query_one(f"#dbt-setup-{field}", Button)
    async with asyncio.timeout(3):
        while button.has_class("-active"):
            await pilot.pause(.03)
    assert await pilot.click(button)
    await screen.ide.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.postgres
@async_test
async def test_pagila_create_cancel_directory_correction_and_retry_link(tmp_path, film_source, monkeypatch, pagila_starter):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    session = Session({film_source.id: film_source})
    app = DataPugApp(session)
    project = tmp_path / "my-films"
    async with app.run_test(size=(110, 38)) as pilot:
        screen = await open_preset(app, pilot)
        directory = screen.query_one("#dbt-setup-directory", Input)
        default = Path(directory.value).expanduser()
        assert default == tmp_path / "pagila_analytics" and not default.exists()
        assert str(screen.query_one("#dbt-setup-create", Button).label) == "Create"
        await click(screen, pilot, "cancel")
        assert app.screen is not screen and not session.dbt_enabled and not default.exists()

        screen = await open_preset(app, pilot)
        default.mkdir()
        keep = default / "keep.txt"
        keep.write_bytes(b"already occupied")
        await click(screen, pilot, "create")
        assert app.screen is screen and "empty directory" in str(screen.query_one("#dbt-setup-message", Static).content)
        assert list(default.iterdir()) == [keep] and keep.read_bytes() == b"already occupied"
        assert not session.dbt_enabled
        screen.query_one("#dbt-setup-directory", Input).value = str(project)
        with monkeypatch.context() as failure:
            failure.setattr(app, "link_new_dbt_project", lambda source, home, *, target: None)
            await click(screen, pilot, "create")
        assert app.screen is screen and not session.dbt_enabled
        assert "Retry Link" in str(screen.query_one("#dbt-setup-message", Static).content)
        # External edits between publication and a link retry must survive.
        readme = project / "README.md"
        readme.write_text("# Project notes", encoding="utf-8")
        await click(screen, pilot, "create")
        assert isinstance(app.screen, AIProviderScreen) and session.source is film_source
        await pilot.press("escape")
        assert app.screen is app.screen_stack[0] and app.editor.text == "# Project notes"
        assert session.dbt_enabled and session.dbt_project_dir == str(project)
        assert not session.history
    sources = yaml.safe_load((project / "models/sources.yml").read_bytes())["sources"]
    assert sources[0]["schema"] == "public" and sources[0]["tables"][0]["identifier"] == "film"
    assert (project / "models/pagila_analytics_row_count.sql").is_file()
    assert 'staged."film_id"' in (project / "tests/valid_input_key.sql").read_text(encoding="utf-8")
    assert (project / "profiles.yml.example").is_file() and not (project / "profiles.yml").exists()


@pytest.mark.postgres
@async_test
async def test_pagila_refuses_missing_key_and_replaced_source(tmp_path, film_source, monkeypatch, pagila_starter):
    session = Session({film_source.id: film_source})
    previous_project = str(tmp_path / "previous project")
    session.workspace["source_workspaces"][session.source_key()].update(dbt_project_dir=previous_project, dbt_enabled=False)
    app = DataPugApp(session)
    project = tmp_path / "films"
    async with app.run_test(size=(110, 38)) as pilot:
        screen = await open_preset(app, pilot)
        info = str(screen.query_one("#dbt-setup-create-info", Static).content)
        assert previous_project in info and "not its files" in info and "No SQL" in info
        screen.query_one("#dbt-setup-directory", Input).value = str(project)
        message = screen.query_one("#dbt-setup-message", Static)
        film_source.con.execute("ALTER TABLE public.film RENAME COLUMN film_id TO old_id")
        refresh_source_schema(film_source)
        await click(screen, pilot, "create")
        assert app.screen is screen and "film_id" in str(message.content)
        film_source.con.execute("ALTER TABLE public.film RENAME COLUMN old_id TO film_id")
        film_source.con.execute("ALTER TABLE public.payment RENAME COLUMN amount TO old_amount")
        refresh_source_schema(film_source)
        await click(screen, pilot, "create")
        assert app.screen is screen and "public.payment" in str(message.content) and "amount" in str(message.content)
        assert not project.exists()
        film_source.con.execute("ALTER TABLE public.payment RENAME COLUMN old_amount TO amount")
        refresh_source_schema(film_source)
        with monkeypatch.context() as changed:
            changed.setitem(session.sources, film_source.id, replace(film_source))
            await click(screen, pilot, "create")
            assert app.screen is screen and "source or project link changed" in str(message.content)
        with monkeypatch.context() as changed:
            changed.setattr(film_source, "workspace_key", "different-workspace")
            await click(screen, pilot, "create")
            assert app.screen is screen and "source or project link changed" in str(message.content)
        state = session.workspace["source_workspaces"][session.source_key()]
        with monkeypatch.context() as changed:
            changed.setitem(state, "dbt_project_dir", str(tmp_path / "new link"))
            await click(screen, pilot, "create")
            assert "source or project link changed" in str(message.content) and not project.exists()
        await pilot.press("escape")
        assert app.screen is not screen and not project.exists() and not session.dbt_enabled


@pytest.mark.postgres
@pytest.mark.parametrize("enable_dbt", [False, True])
@async_test
async def test_load_docker_example_from_guide(tmp_path, film_source, enable_dbt, pagila_starter):
    session = Session()
    app = DataPugApp(session, start_setup=True)
    project = tmp_path / "example-project"
    params = psycopg.conninfo.conninfo_to_dict(os.environ["DATAPUG_TEST_POSTGRES_DSN"])
    try:
        async with app.run_test(size=(100, 35)) as pilot:
            guide = app.screen
            assert await pilot.click("#guide-example")
            assert not app.screen.query_one("#example-dbt", Checkbox).value
            if enable_dbt:
                assert await pilot.click("#example-dbt")
            assert await pilot.click("#example-postgres")
            form = app.screen
            for name in ("host", "port", "database", "user", "schema"):
                form.query_one(f"#postgres-{name}", Input).value = str(film_source.postgres[name])
            form.query_one("#postgres-sslmode", Select).value = film_source.postgres["sslmode"]
            form.query_one("#postgres-password", Input).value = params.get("password") or os.getenv("PGPASSWORD") or "test"
            form.query_one("#add", Button).focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert session.source_connected() and session.source.postgres["database"] == film_source.postgres["database"]
            assert not session.dbt_enabled and not project.exists()
            if enable_dbt:
                screen = app.screen
                assert isinstance(screen, DbtSetupScreen)
                screen.query_one("#dbt-setup-directory", Input).value = str(project)
                assert not project.exists()
                await pilot.press("enter")
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert isinstance(app.screen, AIProviderScreen)
                await pilot.press("escape")
                assert app.screen is app.screen_stack[0] and guide not in app.screen_stack
                assert app.editor.text == (project / "README.md").read_text("utf-8")
                assert session.dbt_enabled and session.dbt_project_dir == str(project)
                assert (project / "models/stg_film.sql").is_file()
            else:
                assert app.screen is guide and not session.dbt_enabled and not project.exists()
            assert not session.history
    finally:
        if session.source_connected():
            close_source(session.source)
