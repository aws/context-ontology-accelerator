# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-key builds: single flight for concurrent callers, cached even after the caller gave up."""

from __future__ import annotations

import asyncio

import pytest
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    MemberSpace,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
)
from coa_serve.tier1.value_index import SqlValueIndex

pytestmark = pytest.mark.unit

_DEFS = [
    MetricDefinition(
        metric_id="ns:in_country",
        name="in_country",
        namespace="ns",
        data_source_id="ds-1",
        source_table="members",
        fragment=FragmentMetric(
            name="in_country",
            filters=(Filter("m.country", Op.EQ, param="country"),),
            parameters={"country": MetricParameter("country", ParamType.ENTITY, entity_class="country")},
        ),
        member_space=MemberSpace(source_table="members", member_key="m.id", dimensions={"city": "m.city"}),
    )
]


@pytest.mark.asyncio
async def test_concurrent_callers_share_one_build() -> None:
    calls: list[str] = []
    gate = asyncio.Event()

    async def run_sql(sql, namespace, data_source_id, profile):
        calls.append(sql)
        await gate.wait()
        return [{"v": "x"}]

    index = SqlValueIndex(run_sql)
    first = asyncio.create_task(index.resolver_for("ns", _DEFS, {}))
    second = asyncio.create_task(index.resolver_for("ns", _DEFS, {}))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, second)
    columns = len(set(calls))
    assert len(calls) == columns  # each column read once: the second caller waited for the first build


@pytest.mark.asyncio
async def test_a_cancelled_caller_leaves_no_build_behind_once_it_finishes() -> None:
    started, gate = asyncio.Event(), asyncio.Event()

    async def run_sql(sql, namespace, data_source_id, profile):
        started.set()
        await gate.wait()
        return [{"v": "x"}]

    index = SqlValueIndex(run_sql)
    task = asyncio.create_task(index.resolver_for("ns", _DEFS, {}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(index._builds) == 1
    gate.set()
    for _ in range(50):
        if not index._builds:
            break
        await asyncio.sleep(0.01)
    assert index._builds == {} and len(index._cache) == 1


def _gated_run_sql(gate: asyncio.Event, calls: list[str]):
    async def run_sql(sql, namespace, data_source_id, profile):
        calls.append(sql)
        await gate.wait()
        return [{"v": "x"}]

    return run_sql


@pytest.mark.asyncio
async def test_a_build_that_outlives_its_caller_is_still_cached() -> None:
    gate, calls = asyncio.Event(), []
    index = SqlValueIndex(_gated_run_sql(gate, calls))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(index.resolver_for("ns", _DEFS, {}), timeout=0.05)
    reads = len(calls)
    gate.set()
    for _ in range(50):
        if index._cache:
            break
        await asyncio.sleep(0.01)

    assert await index.resolver_for("ns", _DEFS, {}) is not None
    assert len(calls) == reads


@pytest.mark.asyncio
async def test_a_caller_after_a_timeout_joins_the_running_build() -> None:
    gate, calls = asyncio.Event(), []
    index = SqlValueIndex(_gated_run_sql(gate, calls))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(index.resolver_for("ns", _DEFS, {}), timeout=0.05)
    reads = len(calls)
    second = asyncio.create_task(index.resolver_for("ns", _DEFS, {}))
    await asyncio.sleep(0.01)
    gate.set()

    assert await second is not None
    assert len(calls) == reads
