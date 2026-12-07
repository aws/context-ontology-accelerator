# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A foreign Ossie dataset's ``source`` is read as 1 to 3 identifiers in one pass, whatever its length.

The source is request-controlled and the Ossie schema bounds it only by ``minLength: 1``, so the split must take time
linear in its length: a 64 KB source is refused as fast as a short one.
"""

from __future__ import annotations

import time

import pytest
from coa_metrics.ossie_foreign import table_name

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("source", "table"),
    [
        ("orders", ("orders", False)),
        ("sales.orders", ("sales.orders", False)),
        ("db.sales.orders", ("db.sales.orders", False)),
        ('"Sales".orders', ("Sales.orders", True)),
        ("`db`.sales.`orders`", ("db.sales.orders", True)),
        ("  sales.orders  ", ("sales.orders", False)),
    ],
)
def test_one_to_three_identifiers_are_a_table(source: str, table: tuple[str, bool]) -> None:
    assert table_name(source) == table


@pytest.mark.parametrize(
    "source",
    ["a.b.c.d", "a..b", "a.", ".a", '"a.b"', '"a.b".c', "`a`b", "a b", "a\n.b", "a.b\n.c", "1a", '"a', ""],
)
def test_anything_else_is_not_a_table(source: str) -> None:
    """A part with a trailing newline is not an identifier: each part must be the whole match."""
    assert table_name(source) is None


@pytest.mark.parametrize(
    "source", ["a." * 32_000, '"a".' * 16_000, "a" * 64_000 + "."], ids=["bare-dots", "quoted-dots", "one-long-part"]
)
def test_a_64_kb_source_is_refused_in_linear_time(source: str) -> None:
    started = time.perf_counter()
    assert table_name(source) is None
    assert time.perf_counter() - started < 0.25
