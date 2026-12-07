# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Parser-only tests for the shared SQL field-access policy."""

from __future__ import annotations

import pytest
import sqlglot
from coa_common.sql_safety import dangerous_sql_ast_reason, executable_select_shape_error, parse_sql_for_validation
from sqlglot import exp

pytestmark = pytest.mark.unit

_AMBIGUOUS_FUNCTION = "Ambiguous SQL function expression is not allowed."


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT items[1].quantity FROM orders",
        "SELECT ((items[item_index])).quantity FROM orders",
        "SELECT products['milk'].quantity FROM orders",
        "SELECT ELEMENT_AT(items, 1).quantity FROM orders",
        "SELECT (ELEMENT_AT(items, 1)).quantity FROM orders",
        "SELECT ELEMENT_AT(items, 1).product.name FROM orders",
    ],
)
def test_trino_accepts_field_access_on_single_element_lookup(sql: str) -> None:
    parsed = sqlglot.parse_one(sql, read="trino")
    assert executable_select_shape_error(parsed, dialect="trino") is None


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT ((item)).quantity FROM orders",
        "SELECT (COALESCE(item, default_item)).quantity FROM orders",
        "SELECT pick_item(items).quantity FROM orders",
        "SELECT items[1, 2].quantity FROM orders",
        "SELECT items[1:2].quantity FROM orders",
        "SELECT (CAST(ROW(10) AS ROW(quantity INTEGER))).price",
    ],
)
def test_trino_rejects_other_computed_field_access(sql: str) -> None:
    parsed = sqlglot.parse_one(sql, read="trino")
    assert executable_select_shape_error(parsed, dialect="trino") == _AMBIGUOUS_FUNCTION


def test_trino_rejects_unrecognized_subscript_options() -> None:
    parsed = sqlglot.parse_one("SELECT items[1].quantity FROM orders", read="trino")
    subscript = parsed.find(exp.Bracket)
    assert subscript is not None
    subscript.set("returns_list_for_maps", True)
    assert executable_select_shape_error(parsed, dialect="trino") == _AMBIGUOUS_FUNCTION


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT orders.item.quantity FROM orders",
        'SELECT ((CAST(ROW(10) AS ROW(quantity INTEGER))))."QUANTITY"',
    ],
)
def test_trino_accepts_existing_field_access(sql: str) -> None:
    parsed = sqlglot.parse_one(sql, read="trino")
    assert executable_select_shape_error(parsed, dialect="trino") is None


@pytest.mark.parametrize("dialect", ["postgres", "postgresql", None])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT (items[1]).quantity FROM orders",
        "SELECT (item).quantity FROM orders",
    ],
)
def test_postgres_and_default_keep_conservative_field_access(sql: str, dialect: str | None) -> None:
    parsed = sqlglot.parse_one(sql, read="postgres")
    assert executable_select_shape_error(parsed, dialect=dialect) == _AMBIGUOUS_FUNCTION


@pytest.mark.parametrize("dialect", ["postgres", None])
def test_element_at_field_exception_requires_trino_policy(dialect: str | None) -> None:
    parsed = sqlglot.parse_one("SELECT ELEMENT_AT(items, 1).quantity FROM orders", read="trino")
    assert executable_select_shape_error(parsed, dialect=dialect) == _AMBIGUOUS_FUNCTION


@pytest.mark.parametrize("arguments", ["items", "items, 1, 2"])
def test_trino_rejects_invalid_element_at_arity_before_normalization(arguments: str) -> None:
    with pytest.raises(sqlglot.errors.ParseError, match="ELEMENT_AT requires exactly two arguments"):
        parse_sql_for_validation(sqlglot, f"SELECT ELEMENT_AT({arguments}) FROM orders", "trino")


def test_inline_function_declarations_are_unconditionally_unsafe() -> None:
    declaration = exp.FunctionSpecification(this=exp.to_identifier("fixture_function"))
    assert dangerous_sql_ast_reason(declaration, "trino") == "FunctionSpecification"
