# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Registration probes on declared many->one relationships: early warning only.

A failing probe (a ``toColumns`` value held by more than one row) demotes the relationship
to undeclared, so reads across it refuse ``fan_out_refused`` at compile time. A passing
probe changes nothing: compiled reads keep their query-time duplicate cells.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.measure_probe import probe_statements, register_with_probes
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import BoundSegment, ComposeRefusal, MetricRead, RefusalReason

from .test_metric_read_sql import CATALOG

pytestmark = pytest.mark.unit

_BY_REGION = MetricRead("customer", "sum_amount", segments=(BoundSegment("buyers"),), group_by="customers.region")


def test_one_probe_per_declared_many_to_one_relationship() -> None:
    probes = probe_statements(CATALOG)
    assert probes["orders_to_customers"] == (
        "SELECT t.customer_id FROM suite_d_fm.customers t GROUP BY t.customer_id HAVING COUNT(*) > 1 LIMIT 1"
    )
    assert set(probes) == {r.name for r in CATALOG.relationships}


@pytest.mark.asyncio
async def test_a_failing_probe_demotes_the_relationship_and_warns() -> None:
    async def execute(sql: str) -> list[dict[str, object]]:
        return [{"customer_id": "C1"}] if "suite_d_fm.customers" in sql else []

    registered, warnings = await register_with_probes(CATALOG, execute)
    assert warnings == ("orders_to_customers", "interests_to_customers")
    refused = compile_read(_BY_REGION, registered)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.FAN_OUT_REFUSED


@pytest.mark.asyncio
async def test_a_passing_probe_keeps_the_query_time_duplicate_cells() -> None:
    async def execute(sql: str) -> list[dict[str, object]]:
        return []

    registered, warnings = await register_with_probes(CATALOG, execute)
    assert warnings == ()
    compiled = compile_read(_BY_REGION, registered)
    assert isinstance(compiled, CompiledRead)
    assert "COUNT(*) AS row_count" in compiled.sql and "COUNT(DISTINCT f.order_id) AS fact_count" in compiled.sql
