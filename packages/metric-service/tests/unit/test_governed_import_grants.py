# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed-document imports and dry runs apply the caller's allowedMetrics grant.

No refusal names a governed object outside it.

A hidden metric or segment is a missing one for everything the documents refer to, and ``replace`` never touches
it. An ungranted target is refused with generic 403 before checking its key or name, including dry runs.
Permitted imports with explicit keys require both their names and keys to be granted. An in_use
refusal (an import's or a delete's) reveals no dependent names or counts. The
grant is read for real over a stubbed DynamoDB, on the local SPARQL engine, as in test_d1_governed_delete_grants.py.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics

from .interchange_fixtures import dispatch
from .test_allowed_metrics import USER, _grants
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401  (the RRM table and DAO stub, autouse)
from .test_d1_deletes_clean_up import DELETED, _Registry
from .test_d1_governed_delete_grants import SEGMENT, UNRESTRICTED, _catalog, _grant, _metric_id, _segment_id, _send
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

IN_USE_MESSAGE = "Other objects depend on this one; remove those references first."

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune"), pytest.mark.real_metric_grants]

IMPORT = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
VALIDATE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents&dryRun=true"
NEW_KEY = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
MAX_REVENUE = {"name": "revenue", "dataset": "orders", "measure": {"agg": "MAX", "field": "orders.amount"}}


def _workspace(namespace: str) -> Catalog:
    """Orders and customers (related), a segment ``real`` on customers and a metric ``revenue``."""
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([namespace]), require_segment_semantics=False)
    catalog.register_source(namespace, Source("S1", "sql", "TRINO"))
    for name, key, fields in (
        ("orders", "order_id", [("order_id", "string"), ("customer_id", "string"), ("amount", "decimal")]),
        ("customers", "customer_id", [("customer_id", "string"), ("is_test", "boolean")]),
    ):
        catalog.create_dataset(
            namespace,
            {
                "name": name,
                "source": {"dataSourceId": "S1", "table": name},
                "primaryKey": [key],
                "fields": [{"name": f, "datatype": t} for f, t in fields],
            },
        )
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
        {
            "name": "real",
            "scope": {"entityId": entity.entity_id},
            "body": {"sql": {"predicate": "is_test = FALSE"}},
            "absence": "no_row_or_edge",
        },
    )
    catalog.create_metric(
        namespace, {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    return catalog


def _post(resource: str, body: dict[str, Any], *, identity: bool = True) -> tuple[int, Any]:
    event = {
        "httpMethod": "POST",
        "resource": resource,
        "pathParameters": {"namespaceId": DELETED},
        "body": json.dumps(body),
        "requestContext": {"authorizer": dict(USER)} if identity else {},
    }
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"] or "null")


def _documents(key: str, document: dict[str, Any], *, replace: bool = False) -> dict[str, Any]:
    return {
        "dataSourceId": "S1",
        "replace": replace,
        "documents": [{"kind": "metric", "key": key, "document": document}],
    }


def _measure(metric_id: str) -> Any:
    return _catalog(DELETED).get_metric(DELETED, metric_id).measure


@pytest.mark.parametrize("resource", [IMPORT, VALIDATE])
def test_without_an_identity_nothing_is_read_or_written(resource: str) -> None:
    catalog = _workspace(DELETED)
    revenue = _metric_id(catalog, DELETED, "revenue")
    before = _measure(revenue)
    with _grant("cost"):
        assert _post(resource, _documents(revenue, MAX_REVENUE, replace=True), identity=False) == (
            403,
            {"message": "Access denied"},
        )
    assert _measure(revenue) == before


def test_replace_never_changes_a_hidden_metric() -> None:
    catalog = _workspace(DELETED)
    revenue = _metric_id(catalog, DELETED, "revenue")
    before = _measure(revenue)
    with _grant("cost"):
        status, body = _post(IMPORT, _documents(revenue, MAX_REVENUE, replace=True))
    assert (status, body) == (403, {"message": "Access denied"})
    assert _measure(revenue) == before


@pytest.mark.parametrize("resource", [IMPORT])
def test_an_ungranted_key_gets_the_answer_an_absent_ungranted_key_gets(resource: str) -> None:
    catalog = _workspace(DELETED)
    revenue = _metric_id(catalog, DELETED, "revenue")
    document = {**MAX_REVENUE, "name": "brandNewName"}
    with _grants(UNRESTRICTED):
        visible = _post(resource, _documents(revenue, document))
    with _grant("cost"):
        hidden = _post(resource, _documents(revenue, document))
        missing = _post(resource, _documents(NEW_KEY, document))
    assert visible[0] == 400 and visible[1]["code"] == "duplicate_name", visible
    assert hidden == missing == (403, {"message": "Access denied"})
    assert "revenue" not in json.dumps(hidden)


@pytest.mark.parametrize("resource", [IMPORT])
def test_an_ungranted_name_gets_the_answer_an_absent_ungranted_name_gets(resource: str) -> None:
    _workspace(DELETED)
    with _grants(UNRESTRICTED):
        visible = _post(resource, _documents(NEW_KEY, MAX_REVENUE))
    with _grant("cost"):
        hidden = _post(resource, _documents(NEW_KEY, MAX_REVENUE))
        missing = _post(resource, _documents(NEW_KEY, {**MAX_REVENUE, "name": "brandNewName"}))
    assert visible[0] == 400 and visible[1]["code"] == "duplicate_name", visible
    assert hidden == missing == (403, {"message": "Access denied"})
    assert _metric_id(_catalog(DELETED), DELETED, "revenue") not in json.dumps(hidden)


def test_validation_of_a_hidden_key_or_name_answers_as_for_a_missing_one() -> None:
    catalog = _workspace(DELETED)
    revenue = _metric_id(catalog, DELETED, "revenue")
    with _grant("cost"):
        by_key = _post(VALIDATE, _documents(revenue, {**MAX_REVENUE, "name": "brandNewName"}))
        by_name = _post(VALIDATE, _documents(NEW_KEY, MAX_REVENUE))
    assert by_key == by_name == (403, {"message": "Access denied"}), (by_key, by_name)


@pytest.mark.parametrize("resource", [IMPORT, VALIDATE])
def test_a_reference_to_a_hidden_segment_is_a_reference_to_a_missing_one(resource: str) -> None:
    catalog = _workspace(DELETED)
    hidden_segment = _segment_id(catalog, DELETED, "real")
    made_up = "01BX5ZZKBKACTAV9WEVGEMMVRZ"
    filtered = {"name": "filteredCost", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}
    with _grant("cost", "filteredCost", NEW_KEY):
        hidden = _post(resource, _documents(NEW_KEY, {**filtered, "filters": [{"segment": hidden_segment}]}))
        missing = _post(resource, _documents(NEW_KEY, {**filtered, "filters": [{"segment": made_up}]}))
    assert hidden[0] == missing[0]
    assert json.dumps(hidden).replace(hidden_segment, made_up) == json.dumps(missing)


def test_an_unrestricted_caller_imports_as_before() -> None:
    _workspace(DELETED)
    with _grants(UNRESTRICTED):
        status, body = _post(IMPORT, _documents(NEW_KEY, {**MAX_REVENUE, "name": "maxRevenue"}))
    assert (status, body) == (200, {"imported": 1, "refused": []})


def test_a_delete_whose_dependents_are_hidden_names_none_of_them() -> None:
    catalog = _workspace(DELETED)
    segment = _segment_id(catalog, DELETED, "real")
    hidden = catalog.create_metric(
        DELETED,
        {
            "name": "secretRevenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "filters": [{"segment": segment}],
        },
        "P",
    )
    with _grant("real"):
        status, body = _send("DELETE", SEGMENT, DELETED, segment)
    assert status == 409 and body["code"] == "in_use", body
    assert body["message"] == IN_USE_MESSAGE
    assert hidden.metric_id not in json.dumps(body) and "secretRevenue" not in json.dumps(body)
    assert segment in [s.segment_id for s in _catalog(DELETED).segments(DELETED)]
