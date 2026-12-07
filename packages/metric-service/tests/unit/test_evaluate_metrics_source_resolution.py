# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EvaluateMetrics answers 503 "retry later" only when the sources registry itself cannot be read.

A failed registry read is transient, so the caller may retry. A defect in turning the registered record into a
source is not: retrying cannot help, so it must surface as an error rather than as "the metric catalog is
unavailable".
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
import structlog
from coa_common.governed_model.sources import Source
from coa_metrics.api import evaluate_metrics

pytestmark = pytest.mark.unit

NS = "ns-1"


class _Catalog:
    def entities(self, namespace: str) -> list[Any]:
        return [SimpleNamespace(name="orders", identity=object())]


class _Registry:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def lookup_source(self, namespace: str, source_id: str) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        return {"sourceId": source_id}


Resolver = Callable[[_Registry], Awaitable[Source | None | dict[str, Any]]]


@pytest.fixture
def resolve(monkeypatch: pytest.MonkeyPatch) -> Resolver:
    monkeypatch.setattr(evaluate_metrics, "_entity_source_id", lambda catalog, namespace, identity: "s1")

    def run(registry: _Registry) -> Awaitable[Source | None | dict[str, Any]]:
        monkeypatch.setattr(evaluate_metrics, "_sources_registry", lambda: registry)
        return evaluate_metrics._resolved_source(_Catalog(), NS, {"entity": "orders"}, False)

    return run


@pytest.mark.asyncio
async def test_a_failed_registry_read_is_unavailable_and_logged(resolve: Resolver) -> None:
    with structlog.testing.capture_logs() as logs, pytest.raises(evaluate_metrics._Unavailable):
        await resolve(_Registry(RuntimeError("ThrottlingException")))
    logged = [log for log in logs if log["event"] == "evaluate_metrics_registry_unavailable"]
    assert len(logged) == 1 and logged[0]["error"] == "RuntimeError"
    assert "exc_info" not in logged[0] and "Throttling" not in str(logged)


@pytest.mark.asyncio
async def test_a_defect_reading_the_record_is_not_retry_later(
    resolve: Resolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(item: dict[str, Any]) -> Any:
        raise TypeError("'NoneType' object is not subscriptable")

    monkeypatch.setattr(evaluate_metrics, "source_from_record", broken)
    with pytest.raises(TypeError):
        await resolve(_Registry())


@pytest.mark.asyncio
async def test_a_timed_out_lookup_is_distinct_from_an_absent_record(resolve: Resolver) -> None:
    class TimedOutRegistry(_Registry):
        async def get_source(self, namespace: str, source_id: str) -> dict[str, Any]:
            return {}

        async def lookup_source(self, namespace: str, source_id: str) -> dict[str, Any]:
            raise TimeoutError

    with pytest.raises(evaluate_metrics._Unavailable):
        await resolve(TimedOutRegistry())
