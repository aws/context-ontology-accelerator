# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The shared shape check resolves qualified names against their source.

``executable_select_shape_error`` is the check both the serve firewall and the
metric check run before the function lists, so these forms are refused there
in every dialect whose engine reads ``a.b`` as ``b(a)``.
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_common import testing_sql_cases as cases
from coa_common.sql_qualified_names import applies_to_dialect, stored_column_references
from coa_common.sql_safety import executable_select_shape_error, parse_sql_for_validation, single_sql_statement

pytestmark = pytest.mark.unit

_NON_STORED = cases.non_stored_refused()
_NON_STORED_PG_ONLY = cases.non_stored_refused_pg_only()


def _shape(sql: str, dialect: str) -> str | None:
    return executable_select_shape_error(
        single_sql_statement(parse_sql_for_validation(sqlglot, sql, dialect)), dialect=dialect
    )


@pytest.mark.parametrize("dialect", ["trino", "postgres", "redshift", ""])
@pytest.mark.parametrize(("case", "sql"), _NON_STORED, ids=[c for c, _ in _NON_STORED])
def test_non_stored_forms_are_refused(case, sql, dialect):
    assert _shape(sql, dialect) is not None


@pytest.mark.parametrize("dialect", ["postgres", "redshift", ""])
@pytest.mark.parametrize(("case", "sql"), _NON_STORED_PG_ONLY, ids=[c for c, _ in _NON_STORED_PG_ONLY])
def test_unresolved_qualifier_is_refused_in_the_postgres_family(case, sql, dialect):
    assert _shape(sql, dialect) is not None


@pytest.mark.parametrize("dialect", ["trino", "athena", "presto"])
@pytest.mark.parametrize(("case", "sql"), _NON_STORED_PG_ONLY, ids=[c for c, _ in _NON_STORED_PG_ONLY])
def test_unresolved_qualifier_is_field_access_in_the_trino_family(case, sql, dialect):
    # ``zz.b`` over an unaliased table is the field ``b`` of the ROW column ``zz``:
    # ordinary Athena SQL, with no attribute-notation call. The shape check accepts
    # it and the reference is charged to ``zz`` for the stored-name check.
    assert _shape(sql, dialect) is None


def test_trino_struct_field_access_without_a_table_alias_is_charged_to_the_struct_column():
    parsed = sqlglot.parse_one("SELECT address.city FROM customers", read="trino")
    refs = stored_column_references(parsed, "trino")
    assert [(r.column.sql(), r.name.name, tuple(t.sql() for t in r.stored)) for r in refs] == [
        ("address.city", "address", ("customers",))
    ]


def test_trino_struct_field_access_is_still_refused_in_the_postgres_family():
    # PostgreSQL needs ``(address).city``; a bare ``address.city`` names a relation.
    assert _shape("SELECT address.city FROM customers", "postgres") is not None


@pytest.mark.parametrize("dialect", ["trino", "postgres", "redshift"])
@pytest.mark.parametrize(("case", "sql"), cases.ACCEPTED, ids=[c for c, _ in cases.ACCEPTED])
def test_declared_columns_are_accepted(case, sql, dialect):
    assert _shape(sql, dialect) is None


@pytest.mark.parametrize("dialect", ["mysql", "tsql"])
def test_rule_is_skipped_where_no_attribute_notation_calls_a_function(dialect):
    # MySQL needs an argument list to call a stored function; on SQL Server ``col.Prop``
    # reads a property of a CLR type. Neither calls a server function this way.
    assert not applies_to_dialect(dialect)
    assert _shape("SELECT d.ts_stat FROM (SELECT 1 AS q) d", dialect) is None


def test_redshift_dotted_rule_on_a_computed_value():
    assert _shape("SELECT (x).ts_stat FROM t", "redshift") == "Ambiguous SQL function expression is not allowed."


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT (items[1]).ts_stat FROM orders",
        "SELECT ELEMENT_AT(items, 1).ts_stat FROM orders",
        "SELECT CAST(ROW(a) AS ROW(ts_stat VARCHAR)).ts_stat FROM t",
    ],
)
def test_trino_field_access_refuses_a_refused_name(sql):
    assert _shape(sql, "trino") == "Ambiguous SQL function expression is not allowed."


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT items[1].quantity FROM orders",
        "SELECT ELEMENT_AT(items, 1).quantity FROM orders",
        "SELECT CAST(ROW(o.id, o.amount) AS ROW(id BIGINT, amt DOUBLE)).amt AS amt FROM orders o",
    ],
)
def test_trino_field_access_stays_accepted(sql):
    assert _shape(sql, "trino") is None


def test_stored_references_name_their_tables():
    parsed = sqlglot.parse_one(
        "SELECT c.name, s.customers.ts_stat, o.id FROM customers c, s.customers, orders o", read="trino"
    )
    refs = {(r.column.sql(), tuple(t.sql() for t in r.stored)) for r in stored_column_references(parsed)}
    assert ("c.name", ("customers AS c",)) in refs
    assert ("s.customers.ts_stat", ("s.customers",)) in refs


def test_cte_that_binds_only_case_insensitively_is_also_a_stored_table():
    # PostgreSQL folds ``Customers`` to ``customers`` but keeps ``"Customers"`` exact, so the
    # reference may be the stored table: both readings are checked.
    parsed = sqlglot.parse_one(
        'WITH "Customers" AS (SELECT name FROM t) SELECT customers.name FROM customers', read="postgres"
    )
    refs = stored_column_references(parsed)
    assert refs and refs[0].stored
