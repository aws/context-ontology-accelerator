# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A workspace delete removes every governed object of that workspace, SQL and graph, and nothing else.

The namespace deletion pipeline's metrics step (DeleteMetrics) calls this service's bulk delete with deleteAll. Today
that removes only the legacy metric subjects (typed GovernedMetric); the governed envelopes (GovernedObject), their
revisions (GovernedRevision) and the catalog revision of the workspace stay in its governed-metrics graph. These tests
are red until it removes them, and they pin that another workspace's objects are never touched.

Same-name re-creation: a re-created workspace gets a fresh id (control-plane namespace/service.py:88,
uuid4), and the governed store is keyed by that id, so it never sees the old definitions; the last test pins that.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.refusals import IN_USE, ModelError
from coa_common.governed_model.sources import Source, source_from_record
from coa_metrics import governed_store, neptune_client
from coa_metrics.api import bulk_delete_metrics, evaluate_metrics, metric_api_handler
from coa_metrics.neptune_client import MetricDefinition, MetricDialect, MetricNeptuneClient, _named_graph

from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

AFFINITY = Path(__file__).resolve().parents[4] / "packages/metric-graph/tests/fixtures/affinity/demo_catalog.json"
DEMO_SOURCE = json.loads(AFFINITY.read_text())["source"]
DELETED, KEPT = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


def _workspace(namespace: str) -> Catalog:
    """A workspace with SQL objects (datasets, relationship, entity, segment, metric) and the affinity graph objects."""
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([namespace]), require_segment_semantics=False)
    catalog.register_source(namespace, Source("S1", "sql", "TRINO"))
    demo = json.loads(AFFINITY.read_text())
    catalog.register_source(namespace, source_from_record(demo["source"]))
    for name, key, fields in (
        ("orders", "order_id", [("order_id", "string"), ("customer_id", "string"), ("amount", "decimal")]),
        ("customers", "customer_id", [("customer_id", "string"), ("is_test", "boolean")]),
    ):
        document = {
            "name": name,
            "source": {"dataSourceId": "S1", "table": name},
            "primaryKey": [key],
            "fields": [{"name": f, "datatype": t} for f, t in fields],
        }
        catalog.create_dataset(namespace, document)
    catalog.create_relationship(
        namespace,
        {
            "name": "orders_to_customers",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["customer_id"],
            "toColumns": ["customer_id"],
        },
    )
    entity = catalog.create_entity(
        namespace, {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )
    catalog.create_segment(
        namespace,
        {"name": "real", "scope": {"entityId": entity.entity_id}, "body": {"sql": {"predicate": "is_test = FALSE"}}},
    )
    catalog.create_metric(
        namespace, {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    import_namespace(catalog, namespace, {"documents": demo["documents"], "loss": []}, principal="test")
    return catalog


def _subjects(namespace: str) -> dict[str, int]:
    """Every subject of the workspace's governed-metrics graph and its envelope graph, counted by its rdf:type."""
    graphs = f"<{_named_graph(namespace)}>, <{neptune_client._envelope_graph(namespace)}>"
    rows = neptune_client._sparql_query(  # the module attribute, which the neptune fixture patches
        f"SELECT ?t (COUNT(DISTINCT ?s) AS ?n) WHERE {{ GRAPH ?g {{ ?s ?p ?o . "
        f"OPTIONAL {{ ?s <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> ?t }} }} "
        f"FILTER(?g IN ({graphs})) }} GROUP BY ?t"
    )["results"]["bindings"]
    counts = {row.get("t", {}).get("value", "untyped"): int(row.get("n", {}).get("value", 0)) for row in rows}
    return {kind: n for kind, n in counts.items() if n}  # an empty graph aggregates to one row without a count


def _delete_workspace_metrics(namespace: str) -> dict[str, Any]:
    """The deletion pipeline's DeleteMetrics step: POST /bulk-delete-metrics {"deleteAll": true} for the workspace."""
    event = {  # as deletion_pipeline/delete_metrics.py invokes the Lambda: no API Gateway requestContext
        "httpMethod": "POST",
        "resource": "/namespaces/{namespaceId}/bulk-delete-metrics",
        "pathParameters": {"namespaceId": namespace},
        "body": json.dumps({"deleteAll": True}),
    }
    with patch.object(bulk_delete_metrics, "namespace_status", return_value="DELETING"):
        response = metric_api_handler.handler(event, None)
    assert response["statusCode"] == 200, response
    return json.loads(response["body"])


def test_the_two_workspaces_hold_sql_and_graph_objects_before_the_delete() -> None:
    for namespace in (DELETED, KEPT):
        catalog = _workspace(namespace)
        kinds = {kind for kind in ("dataset", "entity", "segment", "metric") if catalog._store.keys(namespace, kind)}
        assert kinds == {"dataset", "entity", "segment", "metric"}, (namespace, kinds)
        assert any(s.name == "appAffinity" for s in catalog.segments(namespace))  # a graph segment
        assert any(d.name == "orders" for d in catalog.datasets(namespace))  # a SQL dataset


def test_a_workspace_delete_removes_every_governed_object_of_that_workspace() -> None:
    """A namespace wipe removes governed envelopes, revisions and the catalog revision."""
    _workspace(DELETED)
    _workspace(KEPT)
    _delete_workspace_metrics(DELETED)
    left = Catalog(store=governed_store.NeptuneEnvelopeStore([DELETED]), require_segment_semantics=False)
    assert {
        kind: left._store.keys(DELETED, kind) for kind in ("dataset", "entity", "segment", "metric", "relationship")
    } == {kind: [] for kind in ("dataset", "entity", "segment", "metric", "relationship")}
    assert _subjects(DELETED) == {}, "the deleted workspace's governed-metrics graph still holds subjects"


def test_a_workspace_delete_touches_no_other_workspace() -> None:
    """The kept workspace's graph is byte-for-byte what it was (its subject counts, by type)."""
    _workspace(DELETED)
    _workspace(KEPT)
    before = _subjects(KEPT)
    _delete_workspace_metrics(DELETED)
    assert _subjects(KEPT) == before and before


def test_a_recreated_workspace_with_the_same_name_never_sees_the_old_definitions() -> None:
    """The store is keyed by the workspace id, and a re-created workspace gets a fresh id (uuid4)."""
    _workspace(DELETED)
    fresh = "33333333-3333-4333-8333-333333333333"  # the same name re-created: a new id
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([fresh]), require_segment_semantics=False)
    assert catalog.datasets(fresh) == [] and catalog.segments(fresh) == [] and catalog.metrics(fresh) == []
    assert _subjects(fresh) == {}


def _legacy_revenue(namespace: str) -> None:
    """An adopted metric can share its name with a legacy metric; the route deletes both.

    Written as an earlier release left it: the store's own create now refuses a governed metric's name.
    """
    client = MetricNeptuneClient()
    metric = MetricDefinition(
        name="revenue",
        description="revenue",
        data_source_id="S1",
        source_table="orders",
        expression_dialects=[MetricDialect(dialect="TRINO", expression="SUM(amount)")],
    )
    client._ensure_base_vocabulary(namespace)
    triples = "\n".join(client._build_triples(namespace, metric))
    neptune_client._sparql_update(
        f"INSERT DATA {{ GRAPH {neptune_client._iri(_named_graph(namespace))} {{\n{triples}\n}} }}"
    )


def _delete_metric(namespace: str, name: str, view: str | None = "models") -> dict[str, Any]:
    event = {
        "httpMethod": "DELETE",
        "resource": "/namespaces/{namespaceId}/metrics/{name}",
        "pathParameters": {"namespaceId": namespace, "name": name},
        "queryStringParameters": {"view": view} if view else None,
        "body": None,
        "requestContext": {"authorizer": {"principalId": "owner"}},
    }
    with (
        patch("coa_metrics.api.delete_metric._get_opensearch"),
        patch("coa_metrics.api.delete_metric._get_eventbridge"),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()),
    ):
        return metric_api_handler.handler(event, None)


class _Registry:
    """The sources registry the workspace's datasets name: S1 (SQL) and the affinity graph."""

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        sources = {
            "S1": {"sourceId": "S1", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA", "status": "COMPLETED"}
        }
        sources[DEMO_SOURCE["sourceId"]] = {**DEMO_SOURCE, "status": "APPROVED"}
        return sources.get(data_source_id, {})

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        """A registry that answers: the record, or {} for a source it does not hold."""
        return await self.get_source(namespace, data_source_id)

    async def namespace_exists(self, namespace: str) -> bool:
        return True


def _governed_metrics(namespace: str) -> list[str]:
    left = Catalog(store=governed_store.NeptuneEnvelopeStore([namespace]), require_segment_semantics=False)
    return [m.name for m in left.metrics(namespace)]


def test_a_metric_delete_removes_that_metric_s_governed_envelope_too() -> None:
    """DELETE /metrics/{name} removes the legacy subject and the governed envelope of the same name, so the evaluate
    catalog stops serving it. Other metrics, segments and datasets stay; another workspace is untouched."""
    catalog = _workspace(DELETED)
    _workspace(KEPT)
    _legacy_revenue(DELETED)
    kept_before = _subjects(KEPT)
    assert "revenue" in _governed_metrics(DELETED)
    assert _delete_metric(DELETED, "revenue")["statusCode"] == 204
    assert "revenue" not in _governed_metrics(DELETED)
    assert MetricNeptuneClient().get_metric(DELETED, "revenue") is None
    others = [m.name for m in catalog.metrics(DELETED) if m.name != "revenue"]
    assert sorted(_governed_metrics(DELETED)) == sorted(others)
    left = Catalog(store=governed_store.NeptuneEnvelopeStore([DELETED]), require_segment_semantics=False)
    assert left.segments(DELETED) and left.datasets(DELETED)
    assert _subjects(KEPT) == kept_before


def test_a_governed_only_metric_is_deleted_by_this_route() -> None:
    """DELETE /metrics/{name} deletes any kind: without a legacy metric of that name it deletes the
    governed one, and nothing else. view=metrics (v0.3.11) deletes raw SQL metrics only: that one is not found."""
    _workspace(DELETED)
    assert _delete_metric(DELETED, "revenue", view="metrics")["statusCode"] == 404
    response = _delete_metric(DELETED, "revenue")
    assert response["statusCode"] == 204
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([DELETED]), require_segment_semantics=False)
    assert "revenue" not in [m.name for m in catalog.metrics(DELETED)]
    assert catalog.segments(DELETED) and catalog.datasets(DELETED)
    assert _delete_metric(DELETED, "revenue")["statusCode"] == 404


def test_a_refused_governed_delete_deletes_nothing() -> None:
    """When the governed delete is refused (in_use; injected, since no object can reference a metric today), the
    answer is 409 and the legacy metric and the envelope both stay."""
    _workspace(DELETED)
    _legacy_revenue(DELETED)
    with patch.object(
        Catalog,
        "delete_all",
        side_effect=ModelError(IN_USE, "the change would break ['segment:s1']", dependents=["segment:s1"]),
    ):
        response = _delete_metric(DELETED, "revenue")
    assert response["statusCode"] == 409 and json.loads(response["body"])["code"] == "in_use"
    # A restJson1 client reads the header before the body's code: a ConflictError whose code is in_use.
    assert response["headers"]["X-Amzn-ErrorType"] == "ConflictError"
    assert MetricNeptuneClient().get_metric(DELETED, "revenue") is not None
    assert "revenue" in _governed_metrics(DELETED)
