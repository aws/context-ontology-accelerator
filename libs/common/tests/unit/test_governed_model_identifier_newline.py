# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed identifier, table, IRI or exact number is the whole value: a trailing newline is not part of it.

``^...$`` with ``re.match`` accepts one trailing newline, so "orders_total\\n" passed as a metric name and could
differ from a visible "orders_total" by an invisible character.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_common.governed_model import _shape
from coa_common.governed_model._values import exact_number
from coa_common.governed_model.refusals import SCHEMA_VALIDATION, ModelError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("check", "value"),
    [
        (_shape.ident, "orders_total\n"),
        (_shape.qualified, "sales.orders\n"),
        (_shape.table, "catalog.sales.orders\n"),
        (_shape.iri, "https://example.test/schema/Household\n"),
    ],
)
def test_a_trailing_newline_is_refused(check, value) -> None:
    with pytest.raises(ModelError) as refused:
        check(value, "metric.name")
    assert refused.value.code == SCHEMA_VALIDATION


def test_the_same_names_without_it_are_kept() -> None:
    assert _shape.ident("orders_total", "metric.name") == "orders_total"
    assert _shape.iri("https://example.test/schema/Household", "x") == "https://example.test/schema/Household"


def test_an_iri_test_reads_the_whole_value() -> None:
    assert _shape.is_iri("https://example.test/schema/Household")
    assert not _shape.is_iri("https://example.test/schema/Household\n")


def test_an_exact_number_with_a_trailing_newline_is_refused() -> None:
    assert exact_number("5", "parameter.default") == Decimal("5")
    with pytest.raises(ModelError) as refused:
        exact_number("5\n", "parameter.default")
    assert refused.value.code == SCHEMA_VALIDATION
