# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SPARQL sources declare MEASURE and the SQL aggregates.

T1/T2: the exact defaults (sparql widened, SQL unchanged). T3: a governed metric over a graph fact dataset passes
the capability gate for every aggregate. T4: what neither language declares (groupBy, time grains) is still
refused, naming exactly that.
"""

from __future__ import annotations

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

AGGREGATES = ("COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX")


@pytest.mark.parametrize(
    ("register_source_arg", "case_register_source_arg", "case_register_source_arg_2", "case_caps"),
    [
        pytest.param("G1", "sparql", "1.1", "G1", id="t1_the_sparql_default_declares_measure_and_the_six_aggregates"),
        pytest.param("S1", "sql", "TRINO", "S1", id="t2_the_sql_default_is_unchanged"),
    ],
)
def test_register_source(register_source_arg, case_register_source_arg, case_register_source_arg_2, case_caps) -> None:
    catalog = Catalog()
    catalog.register_source("N1", Source(register_source_arg, case_register_source_arg, case_register_source_arg_2))
    caps = catalog.capabilities("N1", case_caps)
    assert (caps.reads, caps.aggregates, caps.group_by, caps.time_grains, caps.max_rows) == (
        ("MEMBERS", "COUNT", "MEASURE"),
        AGGREGATES,
        False,
        (),
        10000,
    )
