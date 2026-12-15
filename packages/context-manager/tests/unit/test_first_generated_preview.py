# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An explicit preview must finish before any answer executor or retrieval loop."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from coa_serve import structured_request
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import Orchestrator
from coa_serve.tier1.metric_resolver import MetricMatch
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
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .metric_route_stub import route_client

pytestmark = pytest.mark.unit


def orchestrator(*, view_schema=True):
    metric = AsyncMock()
    metric.match.return_value = MetricMatch(found=True, metric_name="orders", sql_template="SELECT id FROM orders")
    metric.list_all = MagicMock(return_value=[])
    executor, knowledge, structured = AsyncMock(), AsyncMock(), AsyncMock()
    authorizer = MagicMock(wraps=NullCedarAuthorizer())
    authorizer.can_view_source.return_value = view_schema
    firewall = SQLFirewall(cedar_authorizer=authorizer)
    service = Orchestrator(
        metric_resolver=metric,
        knowledge_retriever=knowledge,
        structured_query_tier=structured,
        agentic_retriever=AsyncMock(),
        query_executor=executor,
        firewall=firewall,
    )
    return service, executor, knowledge, structured


@pytest.mark.parametrize("flag", [False, "false"])
async def test_preview_metric_withholds_rows_and_uses_authorized_sql(flag):
    service, executor, knowledge, structured = orchestrator()
    req = InvokeRequest(
        query="orders", namespace="orders", options={"execute": flag, "tierOverride": 1, "includeDebugInfo": True}
    )
    result = (await service.resolve(req)).result
    assert result.result_rows is None
    assert result.query_used == "SELECT id FROM orders"
    assert result.metadata["preview"] == "first-generated"
    executor.execute.assert_not_awaited()
    knowledge.resolve.assert_not_awaited()
    structured.resolve.assert_not_awaited()


async def test_schema_rights_still_apply_to_an_explicit_preview():
    service, executor, _, _ = orchestrator(view_schema=False)
    req = InvokeRequest(
        query="orders", namespace="orders", options={"execute": False, "tierOverride": 1, "includeDebugInfo": True}
    )
    result = (await service.resolve(req)).result
    assert result.query_used is None and result.result_rows is None
    assert result.metadata == {"preview": "first-generated"}
    executor.execute.assert_not_awaited()


@pytest.mark.parametrize("options", [{"tierOverride": 3}, {"mode": "deep-reasoning"}])
async def test_preview_for_retrieval_only_modes_does_not_enter_reasoning_loop(options):
    service, executor, knowledge, structured = orchestrator()
    req = InvokeRequest(query="orders", namespace="orders", options={"execute": False, **options})
    result = (await service.resolve(req)).result
    assert result.result_rows is None and result.metadata["previewReason"]
    executor.execute.assert_not_awaited()
    knowledge.resolve.assert_not_awaited()
    structured.resolve.assert_not_awaited()


async def test_preview_tier2_generates_nothing_without_execution():
    # Tier 2 writes its statement through checks and a model call that may read the source: a preview skips it.
    service, executor, knowledge, structured = orchestrator()
    req = InvokeRequest(query="orders", namespace="orders", options={"execute": False, "tierOverride": 2})
    result = (await service.resolve(req)).result
    assert result.result_rows is None and result.metadata["previewReason"]
    assert result.query_used is None and result.sparql_generated is None
    executor.execute.assert_not_awaited()
    knowledge.resolve.assert_not_awaited()
    structured.resolve.assert_not_awaited()


@pytest.mark.parametrize("language,field", [("SQL", "query_used"), ("SPARQL", "sparql_generated")])
async def test_structured_preview_compiles_with_caller_token(language, field):
    seen = []

    def respond(request):
        seen.append((request.url.path, request.headers["authorization"], request.content))
        return httpx.Response(200, json={"status": "ok", "language": language, "query": "generated"})

    client = route_client(respond, "https://metric.example.test/")
    req = InvokeRequest(query="orders", namespace="orders", options={"execute": False})
    result = (
        await structured_request.resolve(
            client, req, {"entity": "order", "timeoutMs": 1000}, "Bearer example", include_sql=True, include_sparql=True
        )
    ).result
    assert seen == [("/namespaces/orders/evaluate-metrics/compile", "Bearer example", b'{"entity":"order"}')]
    assert getattr(result, field) == "generated" and result.result_rows is None
    assert result.metadata["preview"] == "first-generated"


async def test_cold_governed_preview_uses_authored_values_without_reading_or_poisoning_the_catalog():
    from coa_serve.tier1.governed_route import GovernedCatalogReader, GovernedTier1
    from coa_serve.tier1.matcher.spacy import SpacyMatcher
    from coa_serve.trace import TraceCollector

    from .test_governed_route import API, NS, TOKEN, _body

    body = _body(False)
    paths = []

    def respond(request):
        paths.append(request.url.path)
        assert request.headers["authorization"] == TOKEN
        if request.method == "GET":
            return httpx.Response(200, json=body)
        assert request.url.path.endswith("/evaluate-metrics/compile")
        return httpx.Response(200, json={"status": "ok", "language": "SPARQL", "query": "compiled statement"})

    client = route_client(respond, API)
    values = AsyncMock()
    reader = GovernedCatalogReader(client, values)
    route = GovernedTier1(client, reader, SpacyMatcher())
    request = InvokeRequest(query="how many customers bought jazz", namespace=NS, options={"execute": False})
    result = await route.resolve(request, TOKEN, TraceCollector(), include_sql=True, include_sparql=True)
    assert result.response.result.sparql_generated == "compiled statement"
    assert result.response.result.result_rows is None
    values.values.assert_not_awaited()
    values.values.return_value = ({}, True)
    await reader.read(NS, TOKEN, None)
    # The decoded catalog is kept apart from the views, so the read after the preview is not a second catalog call.
    assert [p.rsplit("/", 1)[-1] for p in paths] == ["catalog", "compile"]


@pytest.mark.parametrize(("status", "compiled"), [("shipped", True), ("pending", False)])
async def test_preview_orders_fragment_uses_only_authored_statuses(status, compiled):
    service, executor, _, _ = orchestrator()
    source_read = AsyncMock()
    service._value_provider = SqlValueIndex(source_read)
    metric = service._metric_resolver
    fragment = FragmentMetric(
        name="order_status",
        filters=(Filter("m.status", Op.EQ, param="status"),),
        parameters={
            "status": MetricParameter("status", ParamType.ENTITY, entity_class="status", allowed_values=("Shipped",))
        },
    )
    definition = MetricDefinition(
        metric_id="orders:status",
        name=fragment.name,
        namespace="orders",
        data_source_id="sales",
        member_space=MemberSpace(source_table="orders", member_key="m.id", subject=("orders",)),
        source_table="orders",
        fragment=fragment,
        synonyms=["with status"],
    )
    metric.fragment_definitions = MagicMock(return_value=[definition])
    metric.exact_name_synonym_match = MagicMock(return_value=MetricMatch(found=False))
    metric.fuzzy_match = MagicMock(
        return_value=MetricMatch(found=True, metric_id="orders:all", residual="status pending")
    )
    req = InvokeRequest(
        query=f"how many orders with status {status}",
        namespace="orders",
        options={"execute": False, "tierOverride": 1, "includeDebugInfo": True},
    )
    result = (await service.resolve(req)).result
    assert result.result_rows is None
    if compiled:
        assert "FROM orders" in result.query_used and "'Shipped'" in result.query_used
    else:
        assert result.query_used is None
    metric.match.assert_not_awaited()
    source_read.assert_not_awaited()
    executor.execute.assert_not_awaited()


async def test_graph_decline_still_allows_an_exact_sql_preview() -> None:
    from coa_serve.tier1.graph.route import GraphOutcome
    from coa_serve.tier1.metric_types import DeclinedMetricContext

    service, executor, _, _ = orchestrator()
    decline = DeclinedMetricContext(
        metric_id="loyal", metric_name="loyal", sql_template="", unhandled_qualifier="orders"
    )
    service._run_graph_tier1 = AsyncMock(return_value=GraphOutcome(declined=decline))
    req = InvokeRequest(
        query="orders", namespace="orders", options={"tierOverride": 1, "execute": False, "includeDebugInfo": True}
    )
    result = (await service.resolve(req)).result
    assert result.query_used == "SELECT id FROM orders"
    executor.execute.assert_not_awaited()


async def test_structured_preview_accepts_success_with_withheld_query() -> None:
    client = AsyncMock()
    client.compile.return_value = (200, {"status": "ok", "language": "SQL"})
    req = InvokeRequest(query="orders", namespace="orders", options={"execute": False})
    result = (
        await structured_request.resolve(client, req, {"entity": "order"}, "Bearer example", include_sql=True)
    ).result
    assert result.confidence.score == 1.0
    assert result.query_used is None and "previewReason" not in result.metadata


@pytest.mark.parametrize(
    "fields", [{"language": "SQL", "query": value} for value in ([], 123, "")] + [{}, {"language": "Q"}]
)
async def test_structured_preview_rejects_a_malformed_compiler_artifact(fields: dict[str, object]) -> None:
    client = AsyncMock()
    client.compile.return_value = (200, {"status": "ok", **fields})
    req = InvokeRequest(query="orders", namespace="orders", options={"execute": False})
    result = (
        await structured_request.resolve(client, req, {"entity": "order"}, "Bearer example", include_sql=True)
    ).result
    assert result.confidence.score == 0.0 and result.query_used is None
