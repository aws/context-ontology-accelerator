# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ossie reports every created catalog object once, including extension-only objects."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_control_plane_server.models.import_metrics_response_content import (  # type: ignore[import-untyped]
    ImportMetricsResponseContent,
)
from coa_metrics import ossie
from coa_metrics.api import metric_api_handler

from . import golden_compat as gc

pytestmark = pytest.mark.unit

CASES = [
    pytest.param(True, True, 2, id="dataset-and-raw-metric"),
    pytest.param(False, True, 1, id="raw-metric-only"),
    pytest.param(True, False, 1, id="dataset-only"),
]


def _catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source(gc.NAMESPACE, Source(gc.SQL_SOURCE["sourceId"], "sql", "TRINO"))
    return catalog


def _file(dataset: bool, metric: bool) -> str:
    catalog = _catalog()
    if dataset:
        catalog.create_dataset(
            gc.NAMESPACE,
            {
                "name": "orders",
                "source": {"dataSourceId": gc.SQL_SOURCE["sourceId"], "table": "sales.orders"},
                "primaryKey": ["id"],
                "fields": [{"name": "id", "datatype": "string"}],
            },
        )
    if metric:
        catalog.create_metric(
            gc.NAMESPACE,
            {
                "name": "order_count",
                "measure": {
                    "sqlStatement": {
                        "dialects": {"TRINO": "SELECT COUNT(*) FROM sales.orders"},
                        "sourceTable": "sales.orders",
                        "dataSourceId": gc.SQL_SOURCE["sourceId"],
                    }
                },
            },
            gc.PRINCIPAL,
        )
    document, _ = ossie.export_ossie(catalog, gc.NAMESPACE, name="orders")
    if not dataset:
        # The pinned schema needs a dataset entry. Export's unkeyed table hint
        # creates no dataset, so the metric is the only imported object.
        assert all(not d.get("primary_key") for d in document["datasets"])
    if metric:
        payload = next(json.loads(e["data"]) for e in document["custom_extensions"] if e["vendor_name"] == "COA")
        assert [m["name"] for m in payload["metrics"]] == ["order_count"]
        assert document.get("metrics", []) == []
    return ossie.dump(document)


@pytest.mark.parametrize(("dataset", "metric", "expected"), CASES)
def test_ossie_counts_every_created_dataset_and_root_sql_metric(dataset: bool, metric: bool, expected: int) -> None:
    catalog = _catalog()
    report = ossie.import_ossie(_file(dataset, metric), catalog, gc.NAMESPACE, gc.PRINCIPAL)
    assert len(catalog.datasets(gc.NAMESPACE)) == int(dataset)
    assert len(catalog.metrics(gc.NAMESPACE)) == int(metric)
    assert report["imported"] == expected


@pytest.mark.parametrize(("dataset", "metric", "expected"), CASES)
def test_unified_import_reports_every_created_ossie_object(dataset: bool, metric: bool, expected: int) -> None:
    event: dict[str, Any] = {
        "httpMethod": "POST",
        "resource": "/namespaces/{namespaceId}/import-metrics",
        "pathParameters": {"namespaceId": gc.NAMESPACE},
        "body": json.dumps({"documentFormat": "ossie", "content": _file(dataset, metric)}),
        "requestContext": {"authorizer": {"principalId": gc.PRINCIPAL, "email": gc.PRINCIPAL}},
    }
    with gc.local_store():
        response = metric_api_handler.handler(event, None)
        assert response["statusCode"] == 200, response
        envelope = json.loads(response["body"])
        parsed = ImportMetricsResponseContent.from_dict(envelope)
        assert parsed is not None and parsed.result.actual_instance is not None
        assert envelope["documentFormat"] == "ossie"
        assert set(envelope["result"]) == {"ossie"}
        stored = gc._stored()
        documents = stored["governed"]["documents"]
        assert sum(d["kind"] == "dataset" for d in documents) == int(dataset)
        assert [d["document"]["name"] for d in documents if d["kind"] == "metric"] == (
            ["order_count"] if metric else []
        )
        # The legacy list projects the same stored raw metric; it is not an
        # additional imported object.
        assert [m["name"] for m in stored["legacy_metrics"]] == (["order_count"] if metric else [])
        assert envelope["result"]["ossie"]["imported"] == expected


OBJECT_CASES = [
    pytest.param("native-relationship", {"dataset": 2, "relationship": 1}, id="native-relationship"),
    pytest.param("model-relationship", {"dataset": 2, "relationship": 1}, id="model-relationship"),
    pytest.param("root-segment", {"dataset": 1, "segment": 1}, id="root-segment"),
    pytest.param("field-segment", {"dataset": 1, "segment": 1}, id="field-segment"),
    pytest.param("foreign-entity", {"dataset": 1, "entity": 1}, id="foreign-generated-entity"),
    pytest.param("foreign-relationship", {"dataset": 2, "entity": 2, "relationship": 1}, id="foreign-relationship"),
    pytest.param("explicit-entity", {"dataset": 1, "entity": 1}, id="explicit-entity-not-counted-twice"),
    pytest.param(
        "mixed",
        {"dataset": 2, "entity": 1, "relationship": 2, "segment": 2, "metric": 2},
        id="mixed-native-and-extension-objects",
    ),
]


def _object_file(kind: str) -> str:
    catalog = _catalog()
    names = ["orders", "customers"] if "relationship" in kind or kind == "mixed" else ["orders"]
    for name in names:
        catalog.create_dataset(
            gc.NAMESPACE,
            {
                "name": name,
                "source": {"dataSourceId": gc.SQL_SOURCE["sourceId"], "table": f"sales.{name}"},
                "primaryKey": ["id"],
                "fields": [{"name": "id", "datatype": "string"}, {"name": "amount", "datatype": "decimal"}],
            },
        )
    relationships = []
    if "relationship" in kind or kind == "mixed":
        paths = ["native", "model"] if kind == "mixed" else ["model" if kind == "model-relationship" else "native"]
        for path in paths:
            relationship = {
                "name": f"orders_to_customers_{path}",
                "from": "orders",
                "to": "customers",
                "cardinality": "MANY_TO_ONE",
                "fromColumns": ["id"],
                "toColumns": ["id"],
            }
            catalog.create_relationship(gc.NAMESPACE, relationship)
            if path == "model":
                relationships.append(relationship)
    if kind in {"root-segment", "field-segment", "mixed"}:
        paths = ["root", "field"] if kind == "mixed" else [kind.partition("-")[0]]
        for path in paths:
            body: dict[str, Any] = {
                "name": f"positive_{path}",
                "scope": {"dataset": "orders"},
                "body": {"sql": {"predicate": "amount >= :floor" if path == "root" else "amount > 0"}},
            }
            if path == "root":
                body["parameters"] = [{"name": "floor", "type": "number", "default": "0"}]
            catalog.create_segment(gc.NAMESPACE, body)
    if kind in {"explicit-entity", "mixed"}:
        catalog.create_entity(
            gc.NAMESPACE,
            {"name": "order", "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["id"]}},
        )
    if kind == "mixed":
        catalog.create_metric(
            gc.NAMESPACE,
            {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}},
            gc.PRINCIPAL,
        )
        catalog.create_metric(
            gc.NAMESPACE,
            {
                "name": "order_count",
                "measure": {
                    "sqlStatement": {
                        "dialects": {"TRINO": "SELECT COUNT(*) FROM sales.orders"},
                        "sourceTable": "sales.orders",
                        "dataSourceId": gc.SQL_SOURCE["sourceId"],
                    }
                },
            },
            gc.PRINCIPAL,
        )
    document, _ = ossie.export_ossie(catalog, gc.NAMESPACE, name="objects")
    if relationships:
        extension = next(e for e in document["custom_extensions"] if e["vendor_name"] == "COA")
        model = json.loads(extension["data"])
        model["relationships"] = relationships
        extension["data"] = json.dumps(model)
        moved = {r["name"] for r in relationships}
        document["relationships"] = [r for r in document["relationships"] if r["name"] not in moved]
    if kind.startswith("foreign-"):
        document.pop("custom_extensions", None)
        for dataset in document["datasets"]:
            dataset.pop("custom_extensions", None)
            for field in dataset["fields"]:
                field.pop("custom_extensions", None)
    return ossie.dump(document)


@pytest.mark.parametrize(("kind", "expected_kinds"), OBJECT_CASES)
def test_ossie_count_equals_every_created_object_once(kind: str, expected_kinds: dict[str, int]) -> None:
    catalog = _catalog()
    report = ossie.import_ossie(
        _object_file(kind), catalog, gc.NAMESPACE, gc.PRINCIPAL, data_source_id=gc.SQL_SOURCE["sourceId"]
    )
    created = catalog.record_keys(gc.NAMESPACE)
    assert Counter(k for k, _ in created) == expected_kinds
    assert report["imported"] == len(created)
