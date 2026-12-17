"""Manual PostgreSQL deadlines are workspace-local and do not relax server limits."""
import asyncio
import csv
from io import StringIO

import pytest
from textual.widgets import Input, OptionList, Static

from datapug.engine import DataSource
from datapug.export import CsvWriter
from datapug.source_keys import profile_key
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.settings import QueryTimeoutScreen, SettingsScreen
from tests.test_native_engine import postgres_source


def test_timeout_editor_persists_only_the_chosen_workspace(tmp_path):
    def offline(database):
        key = profile_key(dict(host="localhost", port=5432, database=database, user="analyst", schema="public", sslmode="prefer"))
        return DataSource(database, database, "", "disconnected", "postgres", connection_key=key)

    dev, other = offline("dev"), offline("other")
    sources = {source.id: source for source in (dev, other)}
    session = Session(sources, data_dir=tmp_path)
    app = DataPugApp(session)

    async def edit():
        async with app.run_test(size=(105, 34)) as pilot:
            await pilot.press("ctrl+comma", "right")
            settings = app.screen
            assert isinstance(settings, SettingsScreen)
            menu = settings.query_one("#settings-menu", OptionList)
            menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.action == "query-timeout")
            await pilot.press("enter")
            form = app.screen
            assert isinstance(form, QueryTimeoutScreen)
            field = form.query_one(Input)
            field.value = "3601"
            await pilot.press("enter")
            assert "3,600" in str(form.query_one("#query-time-error", Static).content)
            await pilot.press("escape")
            assert session.query_timeout(dev) == 30
            await pilot.press("enter")
            app.screen.query_one(Input).value = "75"
            await pilot.press("enter")
            assert app.screen is settings and session.query_timeout(dev) == 75
            assert session.query_timeout(other) == 30

    asyncio.run(edit())
    restored = Session(sources, data_dir=tmp_path)
    assert restored.query_timeout(dev) == 75 and restored.query_timeout(other) == 30
    restored.set_active(other.id)
    with pytest.raises(ValueError, match="original PostgreSQL workspace"):
        restored.set_query_timeout(dev, 120)
    assert restored.query_timeout(other) == 30


def test_manual_run_page_and_export_honor_tighter_budget(postgres_source):
    session = Session({postgres_source.id: postgres_source})
    session.update_settings(default_rows=1)
    postgres_source.con.execute("SET statement_timeout TO 0")
    session.set_query_timeout(postgres_source, 75)
    query = ("SELECT n, (extract(epoch FROM current_setting('statement_timeout')::interval) * 1000)::int AS ms "
             "FROM generate_series(1, 2) AS n ORDER BY n")
    first = session.run(query)
    assert first.rows == [[1, 75000]] and first.page is not None
    session.set_query_timeout(postgres_source, 6)
    assert session.result_page(first, 1).rows == [[2, 6000]]
    postgres_source.con.execute("SET statement_timeout TO '1250ms'")
    csv_result = StringIO()
    assert session.export_result(first.page, CsvWriter(csv_result)) == 2
    assert list(csv.reader(csv_result.getvalue().splitlines())) == [["n", "ms"], ["1", "1250"], ["2", "1250"]]
    assert postgres_source.con.execute("SHOW statement_timeout").fetchone() == ("1250ms",)


def test_expired_manual_query_stops_the_batch_but_preserves_the_session(postgres_source):
    session = Session({postgres_source.id: postgres_source})
    session.set_query_timeout(postgres_source, 1)
    failed, = session.run_all("SELECT pg_sleep(3); CREATE TEMP TABLE should_not_run (n int)")
    assert not failed.ok and ("deadline" in failed.error or "57014" in failed.error)
    assert session.run("SELECT to_regclass('pg_temp.should_not_run') IS NULL").rows == [[True]]
