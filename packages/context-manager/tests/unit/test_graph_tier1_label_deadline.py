# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1's label reads fit inside the request's deadline, and a hung endpoint is not re-read on every request.

The segments are read together, each bounded by the smaller of the read timeout and the time the request has left,
and a failed read is remembered briefly, so the next request declines at once instead of waiting again.
"""

from __future__ import annotations

import asyncio
import re
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from coa_serve.clients.neptune import server_timeout_ms
from coa_serve.deadline import Deadline
from coa_serve.tier1.graph import labels as labels_module
from coa_serve.tier1.graph.catalog import parse_catalog
from coa_serve.tier1.graph.labels import LABEL_READ_TIMEOUT_S, GraphLabelReader
from coa_serve.tier2.sparql.firewall import NEPTUNE_HINTS

from .graph_tier1_fakes import CATALOG_BODY, NAMESPACE, VALUES, FakeEndpoint, client_cache, registry

pytestmark = pytest.mark.unit

_SEGMENTS = parse_catalog(CATALOG_BODY).segments


class _Hung(FakeEndpoint):
    async def query(self, sparql: str, *, max_results: int = 1000):
        self.queries.append((sparql, max_results))
        await asyncio.sleep(10)
        return []


def _passing_firewall() -> MagicMock:
    """The firewall's own parse is not under test here; it takes most of a cold read's time."""
    firewall = MagicMock()
    firewall.check.side_effect = lambda sparql, **_: SimpleNamespace(sparql=sparql, limit=500)
    return firewall


async def test_the_label_reads_end_within_the_request_deadline() -> None:
    reader = GraphLabelReader(
        registry(), client_cache=client_cache(_Hung()), firewall=_passing_firewall(), timeout_s=5.0
    )
    started = time.perf_counter()
    index = await reader.index(NAMESPACE, _SEGMENTS, Deadline(budget_s=0.3))
    # Under the 0.3 s deadline with room for a loaded runner; one 5 s read alone would exceed it.
    assert time.perf_counter() - started < 4.0
    assert index.values() == frozenset()


async def test_a_failed_read_is_not_repeated_on_the_next_request() -> None:
    endpoint = _Hung()
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint), timeout_s=0.05)
    await reader.index(NAMESPACE, _SEGMENTS)
    read = len(endpoint.queries)
    assert read == len({segment.value_class for segment in _SEGMENTS})
    await reader.index(NAMESPACE, _SEGMENTS)
    assert len(endpoint.queries) == read


class _SlowThenWell(FakeEndpoint):
    """Hangs while ``slow`` is set, as an endpoint under load does, then answers from the demo graph."""

    slow = True

    async def query(self, sparql: str, *, max_results: int = 1000):
        if self.slow:
            self.queries.append((sparql, max_results))
            await asyncio.sleep(10)
        return await super().query(sparql, max_results=max_results)


async def test_a_read_cut_short_by_one_callers_deadline_is_not_remembered_for_the_next() -> None:
    endpoint = _SlowThenWell()
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
    hurried = await reader.index(NAMESPACE, _SEGMENTS, Deadline(budget_s=0.05))
    assert hurried.values() == frozenset()
    assert hurried.unread == labels_module.LABEL_READ_FAILED  # the decline says why, not "unrecognised term"
    endpoint.slow = False
    assert len((await reader.index(NAMESPACE, _SEGMENTS, Deadline(budget_s=20))).values()) > 0


class _OneSegmentDown(FakeEndpoint):
    """Fails the brand segment's read only; every other segment reads from the demo graph."""

    async def query(self, sparql: str, *, max_results: int = 1000):
        if "brandAffinity" in sparql:
            raise TimeoutError("one read failed")
        return await super().query(sparql, max_results=max_results)


async def test_one_failed_segment_does_not_relabel_the_whole_index() -> None:
    reader = GraphLabelReader(registry(), client_cache=client_cache(_OneSegmentDown()))
    index = await reader.index(NAMESPACE, _SEGMENTS)
    assert index.values(), "the other segments' values are read"
    assert index.unread == ""  # a decline about them keeps its own reason


async def test_a_remembered_failure_and_a_spent_deadline_still_say_the_values_could_not_be_read() -> None:
    endpoint = _Hung()
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint), timeout_s=0.05)
    first = await reader.index(NAMESPACE, _SEGMENTS)  # a full-timeout failure: remembered for the next request
    assert first.unread == labels_module.LABEL_READ_FAILED
    assert (await reader.index(NAMESPACE, _SEGMENTS)).unread == labels_module.LABEL_READ_FAILED
    fresh = GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint()))
    assert (await fresh.index(NAMESPACE, _SEGMENTS, Deadline(budget_s=0))).unread == labels_module.LABEL_READ_FAILED


class TestServerTimeout:
    """Without the hint, a read the client gives up on (``LABEL_READ_TIMEOUT_S``) keeps running on the cluster."""

    _HINT = re.compile(rf"<{re.escape(NEPTUNE_HINTS)}Query> <{re.escape(NEPTUNE_HINTS)}queryTimeout> (\d+) \.")

    @pytest.fixture(autouse=True)
    def _platform_cluster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NEPTUNE_ENDPOINT", "coa-platform.cluster-abc.us-east-1.neptune.amazonaws.com")

    async def _read(self, deadline: Deadline | None = None) -> tuple[int, set[str]]:
        endpoint = FakeEndpoint()
        values = await GraphLabelReader(registry(), client_cache=client_cache(endpoint)).index(
            NAMESPACE, [_SEGMENTS[0]], deadline
        )
        ((sparql, _),) = endpoint.queries
        (hint,) = self._HINT.findall(sparql)
        return int(hint), {v.iri for v in values.values()}

    async def test_the_label_read_carries_the_server_timeout_and_still_reads_the_values(self) -> None:
        hint, iris = await self._read()
        assert hint == min(server_timeout_ms(), int(LABEL_READ_TIMEOUT_S * 1000))
        assert iris == set(VALUES[_SEGMENTS[0].value_class])

    async def test_the_server_timeout_is_no_longer_than_the_request_has_left(self) -> None:
        hint, _ = await self._read(Deadline(budget_s=1.5))
        assert 0 < hint <= 1500
