# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Refusals before execution report 0 answer executions and 0 fallbacks, with lookups counted apart.

End to end through the handler, on both backends. The recording seam counts registry and namespace lookups
(on the sources registry), answer executions (on the SQL executor or the graph runtime) and fallbacks
(every Tier 2 / Tier 3 entry point, as in the tests). A configuration-stage and a composition-stage
refusal each show lookups > 0 beside 0 executions and 0 fallbacks.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_graph import SOCCER_MOMS_INTO_JAZZ, _demo, declare_member
from .test_evaluate_metrics_handler import CALL, CELLS, PG_ITEM, ROUTE, _Executor, _governed, _Sources
from .test_evaluate_metrics_no_fallback import ENTRY_POINTS, _recorder
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]
GRAPH_ITEM = {"sourceId": "G1", "sourceSubType": "RDF_SPARQL"}


@pytest.fixture
def fallbacks() -> Iterator[list[str]]:
    """Every Tier 2 / Tier 3 invocation (the recording seam)."""
    invoked: list[str] = []
    with ExitStack() as stack:
        for cls, attr in ENTRY_POINTS:
            stack.enter_context(patch.object(cls, attr, _recorder(invoked, f"{cls.__name__}.{attr}")))
        yield invoked


class _CountingSources(_Sources):
    """Main's registry, counting every lookup the handler makes."""

    def __init__(self, items: dict[str, dict[str, Any]]) -> None:
        super().__init__(items)
        self.namespace_checks = 0

    async def namespace_exists(self, namespace: str) -> bool | None:
        self.namespace_checks += 1
        return await super().namespace_exists(namespace)

    @property
    def lookups(self) -> int:
        return self.namespace_checks + len(self.asked)


class _Runtime:
    """The graph runtime, counting executions; it answers or refuses as the prototype would."""

    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer, self.executions = answer, 0

    def register_measures(self, *_: Any) -> None:
        return None

    def execute_measure(self, *_: Any, **__: Any) -> dict[str, Any]:
        self.executions += int(self.answer.get("status") == "ok" or self.answer.get("stage") == "execution")
        return self.answer


def _sql(call: dict[str, Any], sources: _CountingSources) -> tuple[dict[str, Any], _Executor]:
    executor = _Executor([CELLS])
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=sources),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    return json.loads(response["body"]), executor


def _graph(tmp_path: Path, call: dict[str, Any], runtime: _Runtime, sources: _CountingSources) -> dict[str, Any]:
    env = {"COA_DEMO_GRAPH_CATALOG": str(_demo(tmp_path)), "COA_LOCAL_DEMO": "1"}
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.dict("os.environ", env, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=sources),
        patch("coa_metrics.api.graph_source._runtime", return_value=runtime),
    ):
        response = evaluate_metrics.handler(event, None)
    body: dict[str, Any] = json.loads(response["body"])
    return body


def _counters(body: dict[str, Any], executions: int, sources: _CountingSources, fallbacks: list[str]) -> dict[str, int]:
    return {
        "answerExecutions": body["answerExecutions"],
        "executed": executions,
        "fallbacks": len(fallbacks),
        "lookups": sources.lookups,
    }


def test_sql_configuration_stage_refusal_counts(fallbacks: list[str]) -> None:
    """An engine main executes that is not mapped: refused unsupported_kind after the registry lookups."""
    _governed()
    sources = _CountingSources({"S1": {**PG_ITEM, "configuration": json.dumps({"engine": "SQLSERVER"})}})
    body, executor = _sql(CALL, sources)
    assert (body["status"], body["code"]) == ("refused", "unsupported_kind")
    counters = _counters(body, len(executor.calls), sources, fallbacks)
    assert counters == {"answerExecutions": 0, "executed": 0, "fallbacks": 0, "lookups": 2}


def test_sql_composition_stage_refusal_counts(fallbacks: list[str]) -> None:
    """An undeclared metric: refused by the binder after the registry lookups."""
    _governed()
    sources = _CountingSources({"S1": PG_ITEM})
    body, executor = _sql({**CALL, "metrics": ["no_such_metric"]}, sources)
    assert body["status"] == "refused"
    counters = _counters(body, len(executor.calls), sources, fallbacks)
    assert counters == {"answerExecutions": 0, "executed": 0, "fallbacks": 0, "lookups": 2}


def test_graph_configuration_stage_refusal_counts(tmp_path: Path, fallbacks: list[str]) -> None:
    """An entity not declared on the graph: refused incompatible_member; the runtime never runs."""
    declare_member()
    sources = _CountingSources({"G1": GRAPH_ITEM})
    runtime = _Runtime({"status": "ok", "value": 2, "query": "SELECT 2"})
    body = _graph(tmp_path, {**SOCCER_MOMS_INTO_JAZZ, "entity": "nobody"}, runtime, sources)
    assert (body["status"], body["code"]) == ("refused", "incompatible_member")
    counters = _counters(body, runtime.executions, sources, fallbacks)
    assert counters == {"answerExecutions": 0, "executed": 0, "fallbacks": 0, "lookups": 1}


def test_graph_composition_stage_refusal_counts(tmp_path: Path, fallbacks: list[str]) -> None:
    """The runtime refuses at compilation (an unknown segment): 0 executions are reported."""
    declare_member()
    sources = _CountingSources({"G1": GRAPH_ITEM})
    runtime = _Runtime({"status": "refused", "code": "unknown_metric", "stage": "compilation"})
    body = _graph(tmp_path, {**SOCCER_MOMS_INTO_JAZZ, "segments": [{"segment": "nope"}]}, runtime, sources)
    assert (body["status"], body["code"]) == ("refused", "unknown_metric")
    counters = _counters(body, runtime.executions, sources, fallbacks)
    assert counters == {"answerExecutions": 0, "executed": 0, "fallbacks": 0, "lookups": 1}


def test_lookups_are_not_executions(fallbacks: list[str]) -> None:
    """On an answered SQL call the two counters differ: 2 lookups, 1 execution, still 0 fallbacks."""
    _governed()
    sources = _CountingSources({"S1": PG_ITEM})
    body, executor = _sql(CALL, sources)
    assert body["status"] == "ok"
    counters = _counters(body, len(executor.calls), sources, fallbacks)
    assert counters == {"answerExecutions": 1, "executed": 1, "fallbacks": 0, "lookups": 2}
