# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local SQL binding regressions over an in-memory SQLite database; no deployed fixtures or network."""

from __future__ import annotations

import sqlite3

import pytest
from coa_serve.tier1.metric_resolver import MetricResolver, declared_dimensions

pytestmark = pytest.mark.unit


@pytest.fixture
def revenue_database():
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE revenue (region TEXT, amount INTEGER)")
        connection.executemany("INSERT INTO revenue VALUES (?, ?)", [("EMEA", 1), ("APAC", 100)])
        connection.execute("PRAGMA query_only = ON")
        yield connection


@pytest.mark.parametrize(
    "template",
    [
        "SELECT SUM(amount) FROM revenue WHERE region = :region -- :note",
        "SELECT SUM(amount) FROM revenue /* {note} */ WHERE region = {region}",
        "SELECT SUM(amount) FROM revenue WHERE region = :region AND ':note' = ':note'",
        'SELECT SUM(amount) AS "{note}" FROM revenue WHERE region = {region}',
        "SELECT SUM(amount) FROM revenue WHERE region = :Region OR region = {region}",
    ],
)
def test_live_region_filter_returns_complete_filtered_sum(revenue_database, template):
    sql = MetricResolver.substitute_dimensions(template, {"region": "EMEA"}, declared_dimensions(template))

    assert revenue_database.execute(sql).fetchall() == [(1,)]
    assert revenue_database.execute("SELECT SUM(amount) FROM revenue").fetchall() == [(101,)]


@pytest.mark.parametrize(
    "template",
    [
        "SELECT SUM(amount) FROM revenue -- :region",
        "SELECT SUM(amount) FROM revenue /* {region} */",
    ],
)
def test_comment_only_binding_refuses_before_local_sql_execution(revenue_database, template):
    with pytest.raises(ValueError, match="no placeholder for supplied dimensions"):
        MetricResolver.substitute_dimensions(template, {"region": "EMEA"}, declared_dimensions(template))

    assert revenue_database.execute("SELECT SUM(amount) FROM revenue").fetchall() == [(101,)]


def test_accepted_sql_looking_string_remains_literal_data(revenue_database):
    template = "SELECT SUM(amount) FROM revenue WHERE region = :region"
    value = "EMEA' OR 1=1 --"
    sql = MetricResolver.substitute_dimensions(template, {"region": value}, declared_dimensions(template))

    assert revenue_database.execute(sql).fetchall() == [(None,)]
    assert revenue_database.execute("SELECT COUNT(*) FROM revenue").fetchall() == [(2,)]
