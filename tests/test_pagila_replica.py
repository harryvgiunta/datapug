"""Offline regression checks for user-facing queries on the pinned Pagila snapshot."""
from contextlib import closing
import sqlite3


import pytest

from datapug_dbt.dbt_setup import setup_directory
from datapug_dbt.pagila_project import load_pagila


@pytest.fixture
def database(tmp_path, pagila_starter):
    project = load_pagila(setup_directory(tmp_path / "example"), "sqlite")
    project.write()
    return project.plan.directory.path / project.plan.binaries[0].name


def test_payment_totals_match_the_seven_month_snapshot(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT count(*), count(DISTINCT payment_id), "
                          "sum(CAST(round(amount * 100) AS INTEGER)) FROM payment").fetchone() == (
                              16049, 16049, 6741651)
        assert db.execute("SELECT store, manager, total_sales FROM sales_by_store ORDER BY store").fetchall() == [
            ("Lethbridge,Canada", "Mike Hillyer", 33689.74), ("Woodridge,Australia", "Jon Stephens", 33726.77),
        ]


def test_actor_info_groups_titles_under_their_own_category(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        display, = db.execute("SELECT film_info FROM actor_info WHERE actor_id = 1").fetchone()
        titles = db.execute("""SELECT c.name, f.title FROM film_actor fa JOIN film f USING (film_id)
                               JOIN film_category fc USING (film_id) JOIN category c USING (category_id)
                               WHERE fa.actor_id = 1""").fetchall()
        groups = {}
        for token in display.split(", "):
            if ": " in token:
                category, token = token.split(": ", 1)
                groups[category] = []
            groups[category].append(token)
        assert sorted((c, title) for c, films in groups.items() for title in films) == sorted(titles)
