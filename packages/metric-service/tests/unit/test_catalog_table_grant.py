# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The evaluate catalog and the segment listings show only what the caller's table and column grant lets them read.

Serve keeps a restricted table's names and values from its caller, and EvaluateMetrics refuses to read a table or
a column the grant denies. GetEvaluateCatalog, ListSegments and GetSegment apply the same grant to the definitions
they list: a segment that compares a denied column, a metric over a table the allowlist leaves out, and an entity
anchored on such a table are absent (GetSegment answers 404), and a denied dimension is left off its entity. A graph
dataset's source is named by its id, as on the graph route. A caller with no such restriction sees everything as
before, and a grant whose restriction cannot be read is a retryable 503.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_common import metric_grant_read
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics.api import evaluate_catalog, evaluate_metrics, segment_discovery

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

NS = "N1"
CALLER = {"sub": "u-1", "userId": "analyst@example.test"}


def _catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source(NS, Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    catalog.register_source(NS, Source(data_source_id="G1", language="sparql", dialect="1.1"))
    catalog.create_dataset(
        NS,
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [
                {"name": "customer_id", "datatype": "string"},
                {"name": "region", "datatype": "string", "dimension": True, "filterable": True},
            ],
        },
    )
    catalog.create_dataset(
        NS,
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
    catalog.create_dataset(
        NS,
        {
            "name": "members",
            "source": {"dataSourceId": "G1", "graphClass": "https://example.test/Member"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    catalog.create_relationship(
        NS,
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
        NS,
        {
            "name": "customer",
            "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]},
            "dimensions": ["customers.region"],
        },
    )
    identity = {"kind": "RDF_IRI", "class": "https://example.test/Member", "memberVariable": "member"}
    catalog.create_entity(NS, {"name": "member", "identity": identity})
    catalog.create_segment(
        NS, {"name": "west", "scope": {"dataset": "customers"}, "body": {"sql": {"predicate": "region = 'west'"}}}
    )
    catalog.create_segment(
        NS, {"name": "big_orders", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "amount > 100"}}}
    )
    catalog.create_metric(
        NS, {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    return catalog


class _Grants:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items = items

    def query_all(self, params: Any) -> list[dict[str, Any]]:
        return [i for i in self.items if i["principalKey"] == params.expression_values[":pk"]]


def _grant(**restrictions: Any) -> list[dict[str, Any]]:
    return [{"principalKey": "User::u-1", "resourceId": NS, "role": "data-analyst", **restrictions}]


def _respond(
    handler: Any,
    grants: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    catalog: Catalog | None = None,
    **path: str,
) -> tuple:
    monkeypatch.setenv("RRM_TABLE_NAME", "grants")
    catalog = catalog or _catalog()

    async def namespace_catalog(*_: Any, **__: Any) -> Catalog:
        return catalog

    event = {"pathParameters": {"namespaceId": NS, **path}, "requestContext": {"authorizer": CALLER}}
    with (
        patch.object(metric_grant_read, "_dao", return_value=_Grants(grants)),
        patch.object(evaluate_metrics, "_namespace_catalog", namespace_catalog),
        patch.object(evaluate_catalog, "catalog_shadow_warnings", return_value=[]),
    ):
        response = handler(event, None)
    return response["statusCode"], json.loads(response["body"]), catalog


def _catalog_view(grants: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    status, body, _ = _respond(evaluate_catalog.handler, grants, monkeypatch)
    assert status == 200, body
    return {
        "entities": {e["name"]: e["dimensions"] for e in body["entities"]},
        "segments": sorted(s["name"] for s in body["segments"]),
        "metrics": sorted(m["name"] for m in body["metrics"]),
    }


def _listed(grants: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    status, body, _ = _respond(segment_discovery.list_handler, grants, monkeypatch)
    assert status == 200, body
    return sorted(s["name"] for s in body["segments"])


EVERYTHING = {
    "entities": {"customer": ["customers.region"], "member": []},
    "segments": ["big_orders", "west"],
    "metrics": ["revenue"],
}


@pytest.mark.parametrize(
    "restriction",
    [{}, {"tableAllowlist": ["customers", "orders", "g1"]}, {"columnDenylist": {"orders": []}}],
    ids=["no-restriction", "allowlist-names-everything", "empty-denylist-entry"],
)
def test_a_caller_the_grant_does_not_restrict_sees_the_whole_catalog(
    restriction: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _catalog_view(_grant(**restriction), monkeypatch) == EVERYTHING
    assert _listed(_grant(**restriction), monkeypatch) == ["big_orders", "west"]


@pytest.mark.parametrize(
    ("restriction", "expected"),
    [
        (
            {"tableAllowlist": ["customers"]},
            {"entities": {"customer": ["customers.region"]}, "segments": ["west"], "metrics": []},
        ),
        ({"tableAllowlist": []}, {"entities": {}, "segments": [], "metrics": []}),
        (
            {"columnDenylist": {"orders": ["amount"]}},
            {"entities": {"customer": ["customers.region"], "member": []}, "segments": ["west"], "metrics": []},
        ),
        (
            {"columnDenylist": {"Customers": ["REGION"]}},
            {"entities": {"customer": [], "member": []}, "segments": ["big_orders"], "metrics": ["revenue"]},
        ),
        (
            {"columnDenylist": {"G1": ["https://example.test/region"]}},
            {
                "entities": {"customer": ["customers.region"]},
                "segments": ["big_orders", "west"],
                "metrics": ["revenue"],
            },
        ),
    ],
    ids=["allowlist-leaves-out-orders", "nothing-allowed", "orders-amount-denied", "customers-region-denied",
         "graph-source-denied"],
)  # fmt: skip
def test_a_restricted_caller_sees_only_what_the_grant_lets_them_read(
    restriction: dict[str, Any], expected: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _catalog_view(_grant(**restriction), monkeypatch) == expected
    assert _listed(_grant(**restriction), monkeypatch) == expected["segments"]


def test_get_segment_answers_404_for_a_segment_the_grant_hides(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = _catalog()
    ids = {s.name: s.segment_id for s in catalog.segments(NS)}
    grants = _grant(columnDenylist={"orders": ["amount"]})
    get = segment_discovery.get_handler
    hidden, _, _ = _respond(get, grants, monkeypatch, catalog, segmentId=ids["big_orders"])
    shown, body, _ = _respond(get, grants, monkeypatch, catalog, segmentId=ids["west"])
    assert (hidden, shown, body["segment"]["name"]) == (404, 200, "west")


@pytest.mark.parametrize(
    "handler",
    [evaluate_catalog.handler, segment_discovery.list_handler],
    ids=["catalog", "list-segments"],
)
def test_a_grant_whose_restriction_cannot_be_read_is_a_retryable_503(
    handler: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    status, _, _ = _respond(handler, _grant(tableAllowlist="customers"), monkeypatch)
    assert status == 503
