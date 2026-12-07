# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ListSegments / GetSegment output alone suffices to build an admitted EvaluateMetrics call.

The contract test reads only the discovery response (entity, parameter types, bounds, defaults,
allowedValues, presets) and builds one call per segment and per preset; each is served, never refused
with ``unbound_parameter``, ``undeclared_field``, ``invalid_type`` or ``unknown_preset``.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_control_plane_server.models.get_segment_response_content import GetSegmentResponseContent
from coa_control_plane_server.models.list_segments_response_content import ListSegmentsResponseContent
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics, metric_api_handler
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_handler import CELLS, PG_ITEM, ROUTE, _Executor, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

SEGMENTS_ROUTE = "/namespaces/{namespaceId}/segments"
TOPIC = "https://example.test/topic/"
SEGMENTS = [
    {"name": "real", "scope": {"dataset": "customers"}, "body": {"sql": {"predicate": "is_test = FALSE"}}},
    {
        "name": "credit_tier",
        "scope": {"dataset": "customers"},
        "parameters": [
            {"name": "floor", "type": "number", "minimum": "0", "maximum": "1000000", "default": "100.50"},
            {"name": "tier", "type": "enum", "allowedValues": ["gold", "silver"]},
        ],
        "presets": {"vip": {"floor": "5000", "tier": "gold"}, "rich": {"floor": "250000.75"}},
        "body": {"sql": {"predicate": "credit >= :floor AND tier = :tier"}},
    },
    {
        "name": "about_topic",
        "scope": {"dataset": "customers"},
        "parameters": [
            {
                "name": "topic",
                "type": "entity",
                "entityClass": "https://example.test/Topic",
                "default": f"{TOPIC}sports",
            }
        ],
        "presets": {"news": {"topic": f"{TOPIC}news"}},
        "body": {"sql": {"predicate": "topic = :topic"}},
    },
]
NOT_ADMITTED = {"unbound_parameter", "undeclared_field", "invalid_type", "unknown_preset"}


def _governed() -> dict[str, str]:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [
                {"name": "customer_id", "datatype": "string"},
                {"name": "is_test", "datatype": "boolean"},
                {"name": "credit", "datatype": "decimal"},
                {"name": "tier", "datatype": "string"},
                {"name": "topic", "datatype": "string"},
            ],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "customer_id", "datatype": "string"},
                {"name": "amount", "datatype": "decimal"},
            ],
        },
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "orders_to_customers",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["customer_id"],
            "toColumns": ["customer_id"],
        },
    )
    catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )
    ids = {doc["name"]: catalog.create_segment("N1", doc).segment_id for doc in SEGMENTS}
    catalog.create_metric(
        "N1", {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    return ids


def _get(path: dict[str, str], query: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    resource = SEGMENTS_ROUTE + ("/{segmentId}" if "segmentId" in path else "")
    event = {"httpMethod": "GET", "resource": resource, "pathParameters": path, "queryStringParameters": query}
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})):
        response = metric_api_handler.handler(event, None)
    return response["statusCode"], json.loads(response["body"])


def _json_text(value: Any) -> str:
    """JSON with each Decimal written as an exact JSON number."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(k)}:{_json_text(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_json_text(v) for v in value) + "]"
    return json.dumps(value)


def _filled(parameter: dict[str, Any]) -> Any:
    """A value for a parameter with no default, from its declared type and bounds only."""
    if parameter["type"] == "number":
        return Decimal(parameter.get("minimum", parameter.get("maximum", "0")))
    if parameter["type"] == "enum":
        return parameter["allowedValues"][0]
    raise AssertionError(f"an entity parameter {parameter['name']} with no default cannot be filled from discovery")


def _calls(description: dict[str, Any]) -> list[dict[str, Any]]:
    """One call without a preset and one per preset, built only from the description."""
    out = []
    for preset in [None, *description["presets"]]:
        bound = set(preset["values"]) if preset else set()
        params = {
            p["name"]: _filled(p) for p in description["parameters"] if "default" not in p and p["name"] not in bound
        }
        segment: dict[str, Any] = {"segment": description["segmentId"]}
        if preset:
            segment["preset"] = preset["name"]
        if params:
            segment["params"] = params
        out.append({"entity": description["entity"], "segments": [segment], "metrics": ["revenue"]})
    return out


def _evaluate(call: dict[str, Any]) -> tuple[dict[str, Any], _Executor]:
    executor = _Executor([CELLS])
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": _json_text(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    return json.loads(response["body"]), executor


def test_list_segments_describes_every_segment_in_the_smithy_shape() -> None:
    ids = _governed()
    status, body = _get({"namespaceId": "N1"})
    assert status == 200
    ListSegmentsResponseContent.model_validate(body)
    by_name = {s["name"]: s for s in body["segments"]}
    assert {n: s["segmentId"] for n, s in by_name.items()} == ids
    tier = by_name["credit_tier"]
    assert tier["entity"] == "customer" and tier["revision"] == 1
    assert tier["parameters"][0] == {
        "name": "floor",
        "type": "number",
        "minimum": "0",
        "maximum": "1000000",
        "default": "100.50",
    }
    assert tier["parameters"][1] == {"name": "tier", "type": "enum", "allowedValues": ["gold", "silver"]}
    assert {p["name"]: p["values"] for p in tier["presets"]} == {
        "vip": {"floor": "5000", "tier": "gold"},
        "rich": {"floor": "250000.75"},
    }


def test_every_call_built_from_discovery_is_admitted() -> None:
    _governed()
    _, body = _get({"namespaceId": "N1"})
    calls = [call for description in body["segments"] for call in _calls(description)]
    assert len(calls) == 6
    for call in calls:
        answer, executor = _evaluate(call)
        assert answer.get("code") not in NOT_ADMITTED, (call, answer)
        assert (answer["status"], len(executor.calls)) == ("ok", 1), (call, answer)


def test_get_segment_equals_its_list_entry() -> None:
    ids = _governed()
    _, listed = _get({"namespaceId": "N1"})
    status, body = _get({"namespaceId": "N1", "segmentId": ids["about_topic"]})
    assert status == 200
    GetSegmentResponseContent.model_validate(body)
    assert body["segment"] == next(s for s in listed["segments"] if s["segmentId"] == ids["about_topic"])


def test_an_unknown_segment_or_namespace_is_404() -> None:
    _governed()
    assert _get({"namespaceId": "N1", "segmentId": "01J0000000000000000000NONE"})[0] == 404
    assert _get({"namespaceId": "N2"})[0] == 404


def test_list_segments_pages_in_id_order() -> None:
    ids = _governed()
    status, first = _get({"namespaceId": "N1"}, {"maxResults": "2"})
    assert status == 200 and len(first["segments"]) == 2 and "nextToken" in first
    _, rest = _get({"namespaceId": "N1"}, {"maxResults": "2", "nextToken": first["nextToken"]})
    assert "nextToken" not in rest
    assert [s["segmentId"] for s in first["segments"] + rest["segments"]] == sorted(ids.values())


def test_discovery_exposes_each_declared_operator_and_the_absence_semantics() -> None:
    """A caller sees how each threshold compares and what a missing row means."""
    _governed()
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=True)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    created = catalog.create_segment(
        "N1",
        {
            "name": "credit_above",
            "scope": {"dataset": "customers"},
            "parameters": [
                {"name": "floor", "type": "number", "default": "0", "operator": ">=", "operatorOverride": True},
                {"name": "tier", "type": "enum", "allowedValues": ["gold"], "operator": "="},
            ],
            "absence": "no_row_or_edge",
            "body": {"sql": {"predicate": "credit >= :floor AND tier = :tier"}},
        },
    )
    status, body = _get({"namespaceId": "N1", "segmentId": created.segment_id})
    assert status == 200
    dumped = GetSegmentResponseContent.model_validate(body).model_dump(by_alias=True, exclude_none=True)["segment"]
    assert dumped["absence"] == "no_row_or_edge"
    assert [(p["name"], p["operator"], p.get("operatorOverride", False)) for p in dumped["parameters"]] == [
        ("floor", ">=", True),
        ("tier", "=", False),
    ]
