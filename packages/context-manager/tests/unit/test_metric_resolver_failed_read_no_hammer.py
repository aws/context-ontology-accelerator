# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A failing or throttled Neptune is read once per namespace per LOOKUP_TTL_S, not on every question.

An earlier version of this change retried a failed lazy namespace lookup after 5 s, doubling to 60 s,
so a failing or throttled Neptune was not queried again on every question. On main (eab7efeee) a failed read
is stamped like a successful one (_namespace_read_at) and retried after LOOKUP_TTL_S.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from coa_serve.tier1 import metric_resolver
from coa_serve.tier1.metric_resolver import MetricResolver

pytestmark = pytest.mark.unit


async def _failing_resolver():
    neptune = AsyncMock()
    neptune.query.return_value = []
    now = [1000.0]
    resolver = MetricResolver(neptune_client=neptune, clock=lambda: now[0])
    await resolver.start()
    # The startup refresh counts as a read for LOOKUP_TTL_S; let it go stale before the store fails.
    now[0] += metric_resolver.LOOKUP_TTL_S + 1
    neptune.query.side_effect = RuntimeError("throttled")
    return resolver, neptune, now


async def test_a_burst_of_misses_while_the_store_fails_reads_it_once():
    resolver, neptune, _ = await _failing_resolver()
    before = neptune.query.await_count
    await asyncio.gather(*(resolver.ensure_namespace_loaded("insurance") for _ in range(25)))
    await asyncio.gather(*(resolver.match("what is the loss ratio", "insurance") for _ in range(25)))
    assert neptune.query.await_count == before + 1


async def test_a_failing_store_is_read_again_only_after_the_ttl():
    resolver, neptune, now = await _failing_resolver()
    before = neptune.query.await_count
    await resolver.ensure_namespace_loaded("insurance")
    now[0] += metric_resolver.LOOKUP_TTL_S - 1
    for _ in range(10):
        await resolver.ensure_namespace_loaded("insurance")
        await resolver.match("what is the loss ratio", "insurance")
    assert neptune.query.await_count == before + 1
    now[0] += 2
    await resolver.ensure_namespace_loaded("insurance")
    assert neptune.query.await_count == before + 2
