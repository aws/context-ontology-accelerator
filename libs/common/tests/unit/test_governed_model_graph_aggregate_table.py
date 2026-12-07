# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One governed -> prototype aggregate table, in the shared governed model."""

from __future__ import annotations

import pytest
from coa_common.governed_model.graph_measures import GRAPH_AGGREGATES

pytestmark = pytest.mark.unit

AGGREGATES = ("COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX")


def test_the_one_graph_aggregate_table_covers_every_governed_aggregate() -> None:
    """The governed and graph aggregate names live in one table; COUNT is the graph compiler's fact count."""
    assert set(GRAPH_AGGREGATES) == set(AGGREGATES)
    assert GRAPH_AGGREGATES["COUNT"] == "COUNT_FACTS"
    assert {GRAPH_AGGREGATES[a] for a in ("COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX")} == {
        "COUNT_DISTINCT",
        "SUM",
        "AVG",
        "MIN",
        "MAX",
    }
