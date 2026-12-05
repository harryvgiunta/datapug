"""The Pagila preset is an explicit, catalog-checked PostgreSQL connection."""
from unittest.mock import Mock

import pytest
from textual.app import App
from textual.widgets import Checkbox, Input, Select, Static

from datapug.engine import refresh_source_schema
from datapug.tui.add_source import AddSourceModal
from datapug.tui.session import Session
from tests.test_native_engine import postgres_source as postgres_source
from tests.test_native_tui import async_test


@async_test
async def test_pagila_preset_opens_and_cancels_without_connecting(monkeypatch, credential_backend):
    session = Session()
    build = Mock(side_effect=AssertionError("Unexpected connection"))
    monkeypatch.setattr(session, "build_postgres_source", build)
    app, dismissed = App(), []
    async with app.run_test() as pilot:
        form = AddSourceModal(session, backend="postgres", pagila=True)
        app.push_screen(form, dismissed.append)
        await pilot.pause()
        backend = form.query_one("#source-backend", Select)
        assert backend.disabled and backend.value == "postgres"
        assert not form.query("#postgres-profile") and not form.query("#d1-profile")
        assert [form.query_one(f"#postgres-{name}", Input).value for name in
                ("host", "port", "database", "user", "schema")] == ["127.0.0.1", "55434", "pagila", "datapug", "public"]
        assert form.query_one("#postgres-sslmode", Select).value == "disable"
        assert not form.query_one("#remember-credentials", Checkbox).value
        password = form.query_one("#postgres-password", Input)
        assert password.password and password.value == "" and password.has_focus
        form.action_test()
        await app.workers.wait_for_complete()
        assert "password" in str(form.query_one("#add-source-message", Static).content)
        password.value = "discard-on-cancel"
        await pilot.press("escape")
        assert dismissed == [None] and password.value == ""
    build.assert_not_called()
    assert not session.postgres_profiles and not credential_backend.values


@pytest.mark.parametrize(("film_key", "rental_key", "finish"), [
    (True, True, "add"), (True, True, "cancel"), (True, False, "reject"), (False, True, "reject"),
])
@async_test
async def test_pagila_requires_visible_columns_before_handoff(postgres_source, monkeypatch, credential_backend,
                                                             film_key, rental_key, finish):
    source = postgres_source
    con = source.con
    if any(con.execute("SELECT to_regclass('public.film'), to_regclass('public.rental')").fetchone()):
        pytest.skip("The isolated test database needs unused public.film and public.rental names")
    # Never commit these names. Closing the rejected, canceled or fixture-owned handle rolls them back.
    con.execute("BEGIN")
    con.execute("CREATE TABLE public.film (film_id int)" if film_key else "CREATE TABLE public.film (other int)")
    con.execute("CREATE TABLE public.rental (rental_id int)" if rental_key else "CREATE TABLE public.rental (other int)")
    con.execute("CREATE TEMP TABLE film (film_id int); CREATE TEMP TABLE rental (rental_id int)")
    refresh_source_schema(source)

    session = Session()
    # Hand the form the actual connection that owns these uncommitted relations.
    build = Mock(return_value=source)
    monkeypatch.setattr(session, "build_postgres_source", build)
    app, dismissed = App(), []
    async with app.run_test() as pilot:
        form = AddSourceModal(session, backend="postgres", pagila=True)
        app.push_screen(form, dismissed.append)
        await pilot.pause()
        for name in ("host", "port", "database", "user", "schema"):
            form.query_one(f"#postgres-{name}", Input).value = str(source.postgres[name])
        form.query_one("#postgres-sslmode", Select).value = source.postgres["sslmode"]
        form.query_one("#postgres-password", Input).value = "test-input"
        if finish == "reject":
            form.query_one("#remember-credentials", Checkbox).value = True
        await pilot.pause()
        if finish == "reject":
            form.action_add()
            await app.workers.wait_for_complete()
            assert app.screen is form and not dismissed and form._built is None
            assert "public.rental" in str(form.query_one("#add-source-message", Static).content)
            assert con.closed and source.con is None
            await pilot.press("escape")
        else:
            form.action_test()
            await app.workers.wait_for_complete()
            assert app.screen is form and not dismissed and not con.closed
            assert not session.source_connected() and not session.postgres_profiles
            if finish == "add":
                form.action_add()
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert len(dismissed) == 1 and dismissed[0] is source and not con.closed
                assert len(session.postgres_profiles) == 1 and not Session().postgres_profiles
            else:
                await pilot.press("escape")
                assert con.closed and source.con is None
        if finish != "add":
            assert dismissed == [None] and not session.postgres_profiles and not session.source_connected()
    build.assert_called_once()
    assert not credential_backend.values
