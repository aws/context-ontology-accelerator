# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metric deletion handles adopted records, bulk requests, permissions and store failures.

- DELETE /metrics/{name} of an adopted metric (a governed sqlStatement metric whose legacy subject is its
  projection) answers 204 and still deletes its embedding and announces the delete.
- BulkDeleteMetrics by names or by filter removes the governed envelopes too, under the single delete's rules:
  a refusal is 409 and a failure 503, and nothing is deleted then.
- A store failure on any of the three deletes is 503 with nothing deleted, never an unhandled error.
- A failed grant read on a governed delete is 503 and deletes nothing.
- A segment id is bounded (1..128, identifier characters) and an out-of-contract id is a 400 that does not echo it.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.dao.dynamodb import DynamoDBDAO
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import IN_USE, ModelError
from coa_common.governed_model.sources import Source, source_from_record
from coa_metrics import governed_store
from coa_metrics.api import contract, evaluate_metrics, metric_api_handler
from coa_metrics.neptune_client import MetricNeptuneClient
from coa_serve.clients.sources_registry import SourceRegistryUnavailableError

from .test_allowed_metrics import USER, _grants
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401  (the RRM table and DAO stub, autouse)
from .test_contract_bounds import _SMITHY_DIR, _input_members, _model, _resolved_bound
from .test_d1_deletes_clean_up import DELETED, DEMO_SOURCE, _legacy_revenue, _Registry, _workspace
from .test_governed_store import (
    _main_metric,
    neptune,  # noqa: F401  (the local SPARQL engine fixture)
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune"), pytest.mark.real_metric_grants]

UNRESTRICTED = {"resourceId": DELETED, "role": "data-steward"}
CORRUPT = '{"formatVersion": 1, "kind": "segment", "revision": 1, "document": 7}'


def _send(
    method: str, resource: str, path: dict[str, str], body: Any = None, query: dict[str, str] | None = None
) -> tuple[int, Any, MagicMock, MagicMock]:
    """(status, body, the OpenSearch double, the EventBridge double)."""
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": DELETED, **path},
        "queryStringParameters": query,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": dict(USER)},
    }
    opensearch, events = MagicMock(), MagicMock()
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()),
        patch("coa_metrics.api.delete_metric._get_opensearch", return_value=opensearch),
        patch("coa_metrics.api.delete_metric._get_eventbridge", return_value=events),
        patch("coa_metrics.api.bulk_delete_metrics._get_opensearch", return_value=opensearch),
    ):
        response = metric_api_handler.handler(event, None)
    return response["statusCode"], json.loads(response["body"] or "null"), opensearch, events


def _delete(name: str) -> tuple[int, Any, MagicMock, MagicMock]:
    """DeleteMetric with view=models: the delete of any kind (``revenue`` here is a governed aggregate)."""
    path = {"name": name}
    return _send("DELETE", "/namespaces/{namespaceId}/metrics/{name}", path, query={"view": "models"})


def _bulk(body: dict[str, Any]) -> tuple[int, Any]:
    return _send("POST", "/namespaces/{namespaceId}/bulk-delete-metrics", {}, body)[:2]


def _delete_segment(segment_id: str) -> tuple[int, Any]:
    return _send("DELETE", "/namespaces/{namespaceId}/segments/{segmentId}", {"segmentId": segment_id})[:2]


def _catalog() -> Catalog:
    """The workspace's catalog with its sources registered, so sqlStatement metrics read too."""
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([DELETED]), require_segment_semantics=False)
    catalog.register_source(DELETED, Source("S1", "sql", "TRINO"))
    catalog.register_source(DELETED, source_from_record(DEMO_SOURCE))
    return catalog


def _governed(name: str) -> list[str]:
    return [m.metric_id for m in _catalog().metrics(DELETED) if m.name == name]


def _segment(name: str) -> list[str]:
    return [s.segment_id for s in _catalog().segments(DELETED) if s.name == name]


def _legacy(name: str) -> bool:
    return MetricNeptuneClient().get_metric(DELETED, name) is not None


def _adopted(name: str = "orders_total") -> Catalog:
    catalog = _workspace(DELETED)
    MetricNeptuneClient().create_metric(DELETED, _main_metric(name))
    assert _migrate(catalog, name)
    return catalog


def _migrate(catalog: Catalog, name: str) -> bool:
    """Migrate main's metric ``name`` unchanged, as its first edit would."""
    document = governed_store.governed_request(_main_metric(name))
    return governed_store.migrate_on_edit(catalog, DELETED, name, document, "migration")


def _fail_flush():
    return patch.object(governed_store.NeptuneEnvelopeStore, "flush", side_effect=RuntimeError("Neptune unavailable"))


def test_an_adopted_metric_delete_is_204_and_cleans_up() -> None:
    """The governed delete also removes the legacy projection; the route still answers the delete it made."""
    _adopted()
    with _grants(UNRESTRICTED):
        status, _, opensearch, events = _delete("orders_total")
    assert status == 204
    assert not _legacy("orders_total") and _governed("orders_total") == []
    (call,) = opensearch.delete_metric_embeddings.call_args_list
    assert call.args[:2] == (DELETED, ["orders_total"])
    assert events.put_events.call_count == 1


@pytest.mark.parametrize("body", [{"names": ["revenue"]}, {"filter": {"namePrefix": "rev"}}])
def test_a_bulk_delete_removes_the_governed_envelope_too(body: dict[str, Any]) -> None:
    """The console's multi-select delete leaves no governed revenue for the evaluate catalog to serve."""
    _workspace(DELETED)
    _legacy_revenue(DELETED)
    with _grants(UNRESTRICTED):
        assert _bulk(body) == (200, {"deleted": 1})
    assert not _legacy("revenue") and _governed("revenue") == []
    assert _segment("appAffinity")  # only that metric goes


@pytest.mark.parametrize("body", [{"names": ["revenue"]}, {"filter": {"namePrefix": "rev"}}])
def test_a_refused_bulk_delete_deletes_nothing(body: dict[str, Any]) -> None:
    """A governed refusal (in_use) is the single delete's 409, for the whole request; nothing is deleted.

    The catalog's refusal is injected: no governed object can reference a metric today, and breakage that
    was there before the delete (an unreadable record) no longer refuses it.
    """
    _workspace(DELETED)
    _legacy_revenue(DELETED)
    refused = patch.object(
        Catalog,
        "delete_all",
        side_effect=ModelError(IN_USE, "the change would break ['segment:s1']", dependents=["segment:s1"]),
    )
    with _grants(UNRESTRICTED), refused:
        status, answer = _bulk(body)
    assert status == 409 and answer["code"] == "in_use"
    assert _legacy("revenue") and _governed("revenue")


@pytest.mark.parametrize("body", [{"names": ["revenue"]}, {"filter": {"namePrefix": "rev"}}])
def test_a_failed_bulk_governed_delete_is_503_and_deletes_nothing(body: dict[str, Any]) -> None:
    _workspace(DELETED)
    _legacy_revenue(DELETED)
    with _grants(UNRESTRICTED), _fail_flush():
        assert _bulk(body) == (503, {"message": "the metric catalog is unavailable; retry later"})
    assert _legacy("revenue") and _governed("revenue")


def test_a_failed_governed_delete_on_delete_metric_is_503_and_deletes_nothing() -> None:
    """The governed write fails, so the legacy metric is not deleted either (no partial state)."""
    _workspace(DELETED)
    _legacy_revenue(DELETED)
    with _grants(UNRESTRICTED), _fail_flush():
        status, body, opensearch, _ = _delete("revenue")
    assert (status, body) == (503, {"message": "the metric catalog is unavailable; retry later"})
    assert _legacy("revenue") and _governed("revenue")
    opensearch.delete_metric_embeddings.assert_not_called()


def test_a_failed_legacy_read_on_delete_metric_is_503() -> None:
    """The legacy store failing before any write is 503, not an unhandled error."""
    _workspace(DELETED)
    _legacy_revenue(DELETED)
    with _grants(UNRESTRICTED), patch.object(MetricNeptuneClient, "get_metric", side_effect=RuntimeError("down")):
        assert _delete("revenue")[:2] == (503, {"message": "the metric catalog is unavailable; retry later"})
    assert _legacy("revenue") and _governed("revenue")


@pytest.mark.parametrize("route", ["segment", "metric"])
def test_a_failed_store_write_on_a_governed_delete_is_503_and_deletes_nothing(route: str) -> None:
    """The flush of DeleteSegment, or of DeleteMetric's governed delete, failing is 503."""
    _workspace(DELETED)
    with _grants(UNRESTRICTED), _fail_flush():
        answer = _delete_segment(_segment("appAffinity")[0]) if route == "segment" else _delete("revenue")[:2]
    assert answer == (503, {"message": "the metric catalog is unavailable; retry later"})
    assert _segment("appAffinity") and _governed("revenue")


@pytest.mark.parametrize("route", ["segment", "metric"])
def test_a_failed_grant_read_on_a_governed_delete_is_503_and_deletes_nothing(route: str) -> None:
    """A DynamoDB fault reading the grant is never unrestricted."""
    _workspace(DELETED)

    def broken(self: Any, params: Any) -> list[dict[str, Any]]:
        raise RuntimeError("DynamoDB unavailable")

    with patch.object(DynamoDBDAO, "query_all", broken):
        answer = _delete_segment(_segment("appAffinity")[0]) if route == "segment" else _delete("revenue")[:2]
    assert answer == (503, {"message": "the metric catalog is unavailable; retry later"})
    assert _segment("appAffinity") and _governed("revenue")


def test_a_segment_id_is_bounded_as_the_model_declares() -> None:
    text = _model()
    declared = _resolved_bound(text, _input_members(text, "DeleteSegment")["segmentId"], "length")
    enforced = (getattr(contract, "GOVERNED_ID_MIN_LENGTH", None), getattr(contract, "GOVERNED_ID_MAX_LENGTH", None))
    assert declared == enforced == (1, 128)


@pytest.mark.parametrize("bad", ["x" * 129, "a b", "id/../x"])
def test_an_out_of_contract_segment_id_is_400_not_echoed_and_deletes_nothing(bad: str) -> None:
    _workspace(DELETED)
    with _grants(UNRESTRICTED):
        status, body = _delete_segment(bad)
    assert status == 400 and bad not in json.dumps(body)
    assert _segment("appAffinity") and _governed("revenue")


def test_delete_segment_has_examples() -> None:
    examples = (_SMITHY_DIR / "metric-service-examples.smithy").read_text()
    assert "apply DeleteSegment @examples([" in examples


class _TimedOutRegistry(_Registry):
    """A registry that did not answer: get_source's {} (its timeout answer), and lookup_source raising."""

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return {}

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        raise SourceRegistryUnavailableError("TimeoutError")


class _GoneSourceRegistry(_Registry):
    """A registry that answers, and no longer holds the sources in ``gone`` (deleted): {} from both reads."""

    def __init__(self, gone: set[str]) -> None:
        self.gone = gone

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return {} if data_source_id in self.gone else await super().get_source(namespace, data_source_id)

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return await self.get_source(namespace, data_source_id)


def test_a_registry_timeout_is_503_before_anything_is_deleted() -> None:
    """With the registry answering {} the adopted metric's envelope cannot be read; the delete must not go on
    and delete its legacy projection alone (204 then, and a retry's 404). Both routes answer 503, nothing deleted."""
    _adopted()
    with _grants(UNRESTRICTED), patch.object(evaluate_metrics, "_sources_registry", return_value=_TimedOutRegistry()):
        single = _send_raw("DELETE", "/namespaces/{namespaceId}/metrics/{name}", {"name": "orders_total"})
        bulk = _send_raw("POST", "/namespaces/{namespaceId}/bulk-delete-metrics", {}, {"names": ["orders_total"]})
    assert single == bulk == (503, {"message": "the sources registry is unavailable; retry later"})
    assert _legacy("orders_total") and _governed("orders_total")


def test_an_unrestricted_api_delete_all_deletes_the_governed_envelopes_too() -> None:
    """An API deleteAll deletes every legacy metric and the governed metrics of those names, as one change
    first; the namespace graph itself is not dropped (only the deletion pipeline drops it)."""
    _adopted()
    _legacy_revenue(DELETED)
    with _grants(UNRESTRICTED):
        status, body = _bulk({"deleteAll": True})
    assert (status, body) == (200, {"deleted": 2})
    assert not _legacy("revenue") and not _legacy("orders_total")
    assert _governed("revenue") == [] and _governed("orders_total") == []
    assert _segment("appAffinity") and _segment("real")  # the governed model stays: no graph drop


def test_a_bulk_delete_keeps_a_hidden_name_s_governed_metric() -> None:
    """A name the grant hides is reported not found and neither half of it is deleted."""
    _workspace(DELETED)
    _legacy_revenue(DELETED)
    with _grants({**UNRESTRICTED, "allowedMetrics": ["cost"]}):
        assert _bulk({"names": ["revenue"]}) == (200, {"deleted": 0, "notFound": ["revenue"]})
    assert _legacy("revenue") and _governed("revenue")


def test_the_conflict_error_declares_its_code() -> None:
    """The 409 of the governed deletes carries {code, message}; the model's ConflictError declares
    an optional code, so the console's contract check and the generated clients see it."""
    common = (_SMITHY_DIR / "common.smithy").read_text()
    block = common[common.index("structure ConflictError {") :].split("\n}", 1)[0]
    assert "\n    code: String" in block
    assert "@required\n    code" not in block


def _send_raw(method: str, resource: str, path: dict[str, str], body: Any = None) -> tuple[int, Any]:
    """_send without its own registry patch (the caller's registry stays in force)."""
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": DELETED, **path},
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": dict(USER)},
    }
    with (
        patch("coa_metrics.api.delete_metric._get_opensearch", return_value=MagicMock()),
        patch("coa_metrics.api.delete_metric._get_eventbridge", return_value=MagicMock()),
        patch("coa_metrics.api.bulk_delete_metrics._get_opensearch", return_value=MagicMock()),
    ):
        response = metric_api_handler.handler(event, None)
    return response["statusCode"], json.loads(response["body"] or "null")


def _orphaned_ledger() -> None:
    """A governed dataset on S_GONE, a source that has since been deleted from the registry."""
    catalog = _catalog()
    catalog.register_source(DELETED, Source("S_GONE", "sql", "TRINO"))
    catalog.create_dataset(
        DELETED,
        {
            "name": "ledger",
            "source": {"dataSourceId": "S_GONE", "table": "ledger"},
            "primaryKey": ["entry_id"],
            "fields": [{"name": "entry_id", "datatype": "string"}],
        },
    )


def test_a_dataset_whose_source_is_gone_does_not_block_other_deletes() -> None:
    """An unknown source is absent, not an outage: the other deletes go on (removing what names a source that
    is gone is cleanup); nothing tells the client to retry a condition retrying cannot fix."""
    _workspace(DELETED)
    _legacy_revenue(DELETED)
    _orphaned_ledger()
    MetricNeptuneClient().create_metric(DELETED, _main_metric("legacy_only"))
    gone = patch.object(evaluate_metrics, "_sources_registry", return_value=_GoneSourceRegistry({"S_GONE"}))
    with _grants(UNRESTRICTED), gone:
        legacy_only = _send_raw("DELETE", "/namespaces/{namespaceId}/metrics/{name}", {"name": "legacy_only"})
        twin = _send_raw("DELETE", "/namespaces/{namespaceId}/metrics/{name}", {"name": "revenue"})
        segment = _send_raw(
            "DELETE", "/namespaces/{namespaceId}/segments/{segmentId}", {"segmentId": _segment("appAffinity")[0]}
        )
    assert legacy_only == twin == segment == (204, {})
    assert not _legacy("legacy_only") and not _legacy("revenue") and _governed("revenue") == []
    assert _segment("appAffinity") == []


def test_an_adopted_metric_whose_source_is_gone_is_deleted_whole() -> None:
    """The envelope of a metric whose source is gone is unreadable; it is matched by its
    stored name and deleted with its legacy projection, never left behind."""
    _adopted()
    with (
        _grants(UNRESTRICTED),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_GoneSourceRegistry({"S1"})),
    ):
        answer = _send_raw("DELETE", "/namespaces/{namespaceId}/metrics/{name}", {"name": "orders_total"})
    assert answer == (204, {})
    assert not _legacy("orders_total")
    assert "orders_total" not in _stored_metric_names() and "revenue" in _stored_metric_names()


def _stored_metric_names() -> list[str]:
    """Every stored governed metric's name, readable or not."""
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([DELETED]), require_segment_semantics=False)
    rows = [r for r in catalog.listing(DELETED) if r.kind == "metric"]
    return sorted(str(catalog.stored_document(DELETED, r).get("name")) for r in rows)


@pytest.mark.parametrize("view", [None, "metrics"], ids=["default", "metrics"])
def test_an_unrestricted_delete_all_deletes_many_envelopes_in_bounded_updates(view: str | None) -> None:
    """40 adopted metrics: their envelopes go in several bounded SPARQL updates (the local engine cannot parse
    one update of more than about 20), so the API deleteAll succeeds whole and counts every listed name. Without a
    view the governed-only aggregate ``revenue`` is listed and deleted too; ``view=metrics`` (v0.3.11) leaves it."""
    catalog = _workspace(DELETED)
    for i in range(40):
        MetricNeptuneClient().create_metric(DELETED, _main_metric(f"kpi_{i:02d}"))
    assert all(_migrate(catalog, f"kpi_{i:02d}") for i in range(40))
    query = {"view": view} if view else None
    with _grants(UNRESTRICTED):
        status, body = _send("POST", "/namespaces/{namespaceId}/bulk-delete-metrics", {}, {"deleteAll": True}, query)[
            :2
        ]
    assert (status, body) == (200, {"deleted": 41 if view is None else 40})
    assert [n for n in _stored_metric_names() if n.startswith("kpi_")] == []
    assert ("revenue" in _stored_metric_names()) == (view == "metrics")
    assert not any(_legacy(f"kpi_{i:02d}") for i in range(40))
