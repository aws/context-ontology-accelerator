# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The metric check refuses a qualified name that is not a column of its source.

Stored metric SQL reaches the serve firewall with no model step, so the metric
write check refuses the same forms the firewall's ``validate`` refuses. A name
on a stored table is decided at serve time against the table's columns, which
the write check does not have: it is accepted here and denied at query time
under a ``columnDenylist`` (the serve firewall's tests).
"""

from __future__ import annotations

import pytest
from coa_common import testing_sql_cases as cases
from coa_metrics.validator import check_select_shape

pytestmark = pytest.mark.unit

_NON_STORED = cases.non_stored_refused()
_NON_STORED_PG_ONLY = cases.non_stored_refused_pg_only()
_DIALECTS = ("TRINO", "POSTGRESQL", "REDSHIFT")


@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize(("case", "sql"), _NON_STORED, ids=[c for c, _ in _NON_STORED])
def test_non_stored_forms_are_refused(case, sql, dialect):
    error = check_select_shape(sql, dialect)
    assert error is not None
    assert "Qualified name" in error or "Ambiguous SQL function" in error


@pytest.mark.parametrize("dialect", ("POSTGRESQL", "REDSHIFT"))
@pytest.mark.parametrize(("case", "sql"), _NON_STORED_PG_ONLY, ids=[c for c, _ in _NON_STORED_PG_ONLY])
def test_unresolved_qualifier_is_refused_in_the_postgres_family(case, sql, dialect):
    assert check_select_shape(sql, dialect) is not None


@pytest.mark.parametrize(("case", "sql"), _NON_STORED_PG_ONLY, ids=[c for c, _ in _NON_STORED_PG_ONLY])
def test_unresolved_qualifier_is_trino_field_access(case, sql):
    # Charged to the struct column and decided at serve time, as the stored forms are.
    assert check_select_shape(sql, "TRINO") is None


@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize(("case", "sql"), cases.ACCEPTED, ids=[c for c, _ in cases.ACCEPTED])
def test_declared_columns_are_accepted(case, sql, dialect):
    assert check_select_shape(sql, dialect) is None


@pytest.mark.parametrize(("case", "sql", "denylist"), cases.STORED_DENIED, ids=[c for c, _, _ in cases.STORED_DENIED])
def test_stored_table_forms_are_left_to_serve(case, sql, denylist):
    assert check_select_shape(sql, "POSTGRESQL") is None


@pytest.mark.parametrize("dialect", ("POSTGRESQL", "REDSHIFT"))
@pytest.mark.parametrize(
    ("case", "sql"), cases.STORED_REFUSED_BLOCKED_NAME, ids=[c for c, _ in cases.STORED_REFUSED_BLOCKED_NAME]
)
def test_a_stored_name_spelling_a_blocked_function_is_refused_at_write(case, sql, dialect):
    # No column list is needed: the name alone is refused in the PostgreSQL family.
    error = check_select_shape(sql, dialect)
    assert error is not None and "blocked function" in error


@pytest.mark.parametrize(
    ("case", "sql"), cases.STORED_REFUSED_BLOCKED_NAME, ids=[c for c, _ in cases.STORED_REFUSED_BLOCKED_NAME]
)
def test_the_same_forms_are_accepted_for_trino(case, sql):
    assert check_select_shape(sql, "TRINO") is None


def test_redshift_dotted_rule():
    assert check_select_shape("SELECT (x).ts_stat FROM t", "REDSHIFT") is not None


@pytest.mark.parametrize(
    ("case", "sql"),
    cases.RENDER_WRITES_SQL_REFUSED,
    ids=[c for c, _ in cases.RENDER_WRITES_SQL_REFUSED],
)
@pytest.mark.parametrize("dialect", ("TRINO", "POSTGRESQL", "REDSHIFT"))
def test_a_statement_whose_render_writes_sql_is_refused_at_write(case, sql, dialect):
    # A stored metric is served later on whichever engine its source uses, so the
    # write check refuses the form rather than relying on that engine's executor.
    error = check_select_shape(sql, dialect)
    assert error is not None, f"the write check accepted {sql!r}"
    assert "writes an argument back as SQL" in error or "Qualified name" in error


@pytest.mark.parametrize(
    ("case", "sql"),
    cases.RENDER_WRITES_SQL_ACCEPTED,
    ids=[c for c, _ in cases.RENDER_WRITES_SQL_ACCEPTED],
)
def test_a_real_unit_or_digest_size_is_still_accepted(case, sql):
    assert check_select_shape(sql, "TRINO") is None
