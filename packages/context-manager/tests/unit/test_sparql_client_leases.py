# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A cached SPARQL client is never closed under a request that is still using it.

The cache drops clients on TTL expiry and on LRU pressure. A dropped client that an
in-flight request holds must stay open until that request is done with it.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.sparql_clients import SparqlClientCache
from coa_serve.tier2.ontop.nl_to_sparql import TranslationResult
from coa_serve.tier2.ontop.tbox_context import TBoxContext
from coa_serve.tier2.sparql.strategy import SparqlStrategy
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector

from .sparql_fakes import graph_source

pytestmark = pytest.mark.unit

_NS = "ns-graph"
_SPARQL = "PREFIX ex: <http://example.org/o#>\nSELECT ?ticket WHERE { ?ticket a ex:Ticket }"


@pytest.fixture(autouse=True)
def _platform_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEPTUNE_ENDPOINT", "coa-platform.cluster-abc.us-east-1.neptune.amazonaws.com")


class _SlowClient:
    """Answers after a pause, and fails if it was closed while the query was in flight."""

    def __init__(self, release: asyncio.Event) -> None:
        self._release = release
        self.closed = False

    async def query(self, sparql: str, *, max_results: int = 0) -> list[dict[str, str]]:
        await self._release.wait()
        if self.closed:
            raise RuntimeError("client closed under an in-flight query")
        return [{"ticket": "t1"}]

    async def close(self) -> None:
        self.closed = True


def _source(source_id: str, cluster: str) -> dict[str, object]:
    return graph_source(
        source_id,
        claim=f"GRAPHCLUSTER#us-east-1#{cluster}",
        dataEndpoint=f"db.cluster-{cluster}.us-east-1.neptune.amazonaws.com",
    )


def _strategy(cache: SparqlClientCache) -> SparqlStrategy:
    sources = {"src-a": _source("src-a", "aaa"), "src-b": _source("src-b", "bbb")}
    registry = MagicMock()
    registry.get_source = AsyncMock(side_effect=lambda ns, sid: sources[sid])
    registry.get_graph_cluster_claim = AsyncMock(return_value={"namespaceId": "ns-graph-id"})
    tbox = TBoxContext(classes=[{"uri": "http://example.org/o#Ticket"}], properties=[])
    translation = TranslationResult(sparql=_SPARQL, confidence=0.8, valid=True, tbox_context=tbox, trace_steps=[])
    translator = MagicMock(translate=AsyncMock(return_value=translation))
    return SparqlStrategy(translator=translator, sources_registry=registry, client_cache=cache)


async def _resolve(strategy: SparqlStrategy, source_id: str):
    ctx = StrategyContext(embedding=None, options={"dataSourceId": source_id}, trace=TraceCollector())
    return await strategy.resolve("open tickets", _NS, ctx)


async def _until(predicate) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never held")


@pytest.mark.parametrize(
    ("cache_kwargs", "second_source", "expire"),
    [
        ({"max_size": 1}, "src-b", False),  # max_size=1: src-b evicts src-a's client
        ({"ttl_s": 600}, "src-a", True),  # expired: rebuilt, the old one dropped
    ],
    ids=["lru-eviction", "ttl-expiry"],
)
async def test_a_dropped_client_is_not_closed_while_a_request_is_using_it(cache_kwargs, second_source, expire):
    release = asyncio.Event()
    built: list[_SlowClient] = []
    now = [0.0]

    def factory(config):
        built.append(_SlowClient(release))
        return built[-1]

    cache = SparqlClientCache(**cache_kwargs, factory=factory)
    cache._cache._time_fn = lambda: now[0]  # SparqlClientCache takes no clock
    strategy = _strategy(cache)
    first = asyncio.create_task(_resolve(strategy, "src-a"))
    await _until(lambda: len(built) == 1)
    if expire:
        now[0] = 601.0
    second = asyncio.create_task(_resolve(strategy, second_source))
    await _until(lambda: len(built) == 2)
    for _ in range(5):
        await asyncio.sleep(0)  # give a background close every chance to run
    assert built[0].closed is False

    release.set()
    a, b = await asyncio.gather(first, second)
    assert a is not None and a.rows == [{"ticket": "t1"}]
    assert b is not None and b.rows == [{"ticket": "t1"}]
    await _until(lambda: built[0].closed)  # closed once its last user is done
