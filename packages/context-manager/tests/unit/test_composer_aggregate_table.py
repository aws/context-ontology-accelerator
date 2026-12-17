# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The composer reads an aggregate from its row of the aggregate table.

Its COUNT is a count of distinct members, so it reads the table's distinct-count row. Every aggregate the table
serves composes; any other row is refused with a named reason, never rendered by guess.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from coa_common.governed_model.aggregates import TABLE, AggregateTableError
from coa_serve.tier1.composer.sql.composer import aggregate_of, composer_agg
from coa_serve.tier1.matcher_catalog import _AGGS
from coa_serve.tier1.metric_types import Agg, ComposeRefusal, RefusalReason

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("name", sorted(name for name, row in TABLE.items() if row.served))
def test_every_served_aggregate_composes(name: str) -> None:
    assert isinstance(composer_agg(TABLE[name]), Agg)


@pytest.mark.parametrize("name", sorted(name for name, row in TABLE.items() if not row.served))
def test_any_other_aggregate_is_refused_with_a_reason(name: str) -> None:
    refusal = composer_agg(TABLE[name])
    assert isinstance(refusal, ComposeRefusal) and refusal.reason is RefusalReason.UNSUPPORTED_FEATURE


def test_a_served_row_the_composer_has_no_aggregate_for_names_the_row() -> None:
    with pytest.raises(AggregateTableError, match="serves COUNT_IF, which the SQL composer has no aggregate for"):
        composer_agg(replace(TABLE["COUNT_IF"], served=True))


def test_the_composer_count_is_the_distinct_count_row() -> None:
    assert aggregate_of(Agg.COUNT).distinct
    assert [agg for agg in Agg if aggregate_of(agg).summed] == [Agg.SUM, Agg.AVG]


def test_the_matcher_maps_the_served_aggregates_as_before() -> None:
    assert _AGGS == {
        "COUNT": Agg.COUNT,
        "COUNT_DISTINCT": Agg.COUNT,
        "SUM": Agg.SUM,
        "AVG": Agg.AVG,
        "MIN": Agg.MIN,
        "MAX": Agg.MAX,
    }
