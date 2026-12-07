# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The write routes apply the caller's allowedMetrics grant too: a metric outside it is a missing one.

DeleteMetric, UpdateMetric and BulkDeleteMetrics by names or by filter answer for a denied metric exactly as a
namespace without it answers (the "world without"), and leave it in the store: no delete, no change, no count and no
notFound entry that differs, so a writer can neither change nor detect a metric they may not read. The deletion
pipeline's deleteAll carries no identity and stays allowed. The grant is read for real over a stubbed DynamoDB, as in
test_allowed_metrics.py. The deletes reach main's store alone through ``view=metrics`` (v0.3.11), which this stubs;
deletes of every kind under a grant run on the local engine in ``test_metric_authorization_matrix``.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics.api import governed_deletes
from coa_metrics.api.bulk_delete_metrics import handler as bulk_handler
from coa_metrics.api.delete_metric import handler as delete_handler
from coa_metrics.api.update_metric import handler as update_handler
from coa_metrics.neptune_client import MetricDefinition
from coa_metrics.source_status import PERMISSIVE_ENV

from .test_allowed_metrics import NS, ONLY_REVENUE, USER, WITH_DENIED, WORLD_WITHOUT, _grants, _Neptune
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401  (the RRM table and DAO stub, autouse)

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]


class _Store(_Neptune):
    """The legacy metric store with its writes."""

    def delete_metric(self, namespace: str, name: str) -> bool:
        self.calls.append(("delete_metric", name))
        return self.metrics.pop(name, None) is not None

    def update_metric(self, namespace: str, name: str, metric: MetricDefinition) -> None:
        self.calls.append(("update_metric", name))
        self.metrics[name] = metric

    def delete_all_metrics_for_namespace(self, namespace: str) -> int:
        self.calls.append(("delete_all_metrics_for_namespace", namespace))
        count = len(self.metrics)
        self.metrics.clear()
        return count

    def list_metric_names(self, namespace: str, limit: int = 1000, offset: int = 0) -> list[str]:
        self.calls.append(("list_metric_names", (limit, offset)))
        return list(self.metrics)[offset : offset + limit]

    def delete_metrics_named(self, namespace: str, names: list[str]) -> int:
        self.calls.append(("delete_metrics_named", len(names)))
        return sum(self.metrics.pop(name, None) is not None for name in names)

    def drop_namespace_graph(self, namespace: str) -> None:
        """The deletion pipeline also drops the namespace's governed objects; an API deleteAll never does."""
        self.calls.append(("drop_namespace_graph", namespace))


@pytest.fixture(autouse=True)
def _permissive_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PERMISSIVE_ENV, "true")


def _digests(namespace: str, names: list[str]) -> list[str]:
    """What report mode logs for hidden names: a digest of each, never the name."""
    return sorted(hashlib.sha256(f"{namespace}/{n}".encode()).hexdigest()[:12] for n in names)


def _event(method: str, path: dict[str, str], body: Any = None, *, identity: bool = True) -> dict[str, Any]:
    return {
        "httpMethod": method,
        "pathParameters": {"namespaceId": NS, **path},
        "queryStringParameters": None if method == "PUT" else {"view": "metrics"},
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": dict(USER)} if identity else {},
    }


def _send(handler: Any, module: str, names: list[str], event: dict[str, Any]) -> tuple[int, Any, list[str]]:
    """(status, body, the metrics left in the store)."""
    store = _Store(names)
    with (
        patch(f"coa_metrics.api.{module}._get_neptune", return_value=store),
        patch(f"coa_metrics.api.{module}._get_opensearch", return_value=MagicMock()),
        patch(f"coa_metrics.api.{module}._get_eventbridge", return_value=MagicMock(), create=True),
    ):
        response = handler(event, None)
    return response["statusCode"], json.loads(response["body"] or "null"), sorted(store.metrics)


def _delete(name: str, names: list[str] = WITH_DENIED, **kw: Any) -> tuple[int, Any, list[str]]:
    return _send(delete_handler, "delete_metric", names, _event("DELETE", {"name": name}, **kw))


def _bulk(body: dict[str, Any], names: list[str] = WITH_DENIED, **kw: Any) -> tuple[int, Any, list[str]]:
    return _send(bulk_handler, "bulk_delete_metrics", names, _event("POST", {}, body, **kw))


UPDATE = {
    "description": "Updated",
    "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT SUM(amount) FROM orders"}]},
    "dataSourceId": "ds-1",
    "sourceTable": "orders",
}


def _update(name: str, names: list[str] = WITH_DENIED, **kw: Any) -> tuple[int, Any, list[str]]:
    return _send(update_handler, "update_metric", names, _event("PUT", {"name": name}, UPDATE, **kw))


def _without_denied(answer: tuple[int, Any, list[str]]) -> tuple[int, Any]:
    """The answer alone; the store's contents are asserted separately (the denied metric stays)."""
    return answer[0], answer[1]


def test_delete_of_a_denied_metric_is_missing_and_deletes_nothing() -> None:
    with _grants(ONLY_REVENUE):
        denied = _delete("cost")
        assert (
            _without_denied(denied)
            == _without_denied(_delete("cost", WORLD_WITHOUT))
            == (
                404,
                {"message": "Metric not found in namespace"},
            )
        )
    assert denied[2] == ["cost", "revenue"]


def test_update_of_a_denied_metric_is_uniform_403_and_changes_nothing() -> None:
    with _grants(ONLY_REVENUE):
        denied = _update("cost")
        assert _without_denied(denied) == _without_denied(_update("cost", WORLD_WITHOUT))
        assert denied[:2] == (403, {"message": "Access denied"})
        assert _update("revenue")[0] == 200


@pytest.mark.parametrize("names", [["cost"], ["revenue", "cost"], ["cost", "cosx"]])
def test_bulk_delete_by_names_counts_and_reports_readable_metrics_only(names: list[str]) -> None:
    with _grants(ONLY_REVENUE):
        denied = _bulk({"names": names})
        assert _without_denied(denied) == _without_denied(_bulk({"names": names}, WORLD_WITHOUT))
    assert "cost" in denied[2]


@pytest.mark.parametrize(
    "criteria", [{"namePrefix": "cos"}, {"namePrefix": "c"}, {"dataSourceId": "ds-1"}, {"sourceTable": "orders"}]
)
def test_bulk_delete_by_filter_matches_readable_metrics_only(criteria: dict[str, str]) -> None:
    """The count is the world-without's, so a prefix filter is no oracle for denied names; the denied metric stays."""
    with _grants(ONLY_REVENUE):
        denied = _bulk({"filter": criteria})
        assert _without_denied(denied) == _without_denied(_bulk({"filter": criteria}, WORLD_WITHOUT))
    assert "cost" in denied[2]


@pytest.mark.parametrize("op", ["delete", "update", "names", "filter"])
def test_a_write_without_caller_identity_fails_closed(op: str) -> None:
    with _grants(ONLY_REVENUE):
        status, body, left = {
            "delete": lambda: _delete("revenue", identity=False),
            "update": lambda: _update("revenue", identity=False),
            "names": lambda: _bulk({"names": ["revenue"]}, identity=False),
            "filter": lambda: _bulk({"filter": {"namePrefix": "r"}}, identity=False),
        }[op]()
    assert status == 403 and left == ["cost", "revenue"]


def test_the_deletion_pipeline_s_delete_all_needs_no_identity() -> None:
    """POST /bulk-delete-metrics {"deleteAll": true} as delete_metrics.py invokes the Lambda: no requestContext at all.
    The whole namespace goes, whatever any grant says, and no grant is read."""
    event = {"httpMethod": "POST", "pathParameters": {"namespaceId": NS}, "body": json.dumps({"deleteAll": True})}
    store = _Store(WITH_DENIED)
    with (
        _grants(ONLY_REVENUE),
        patch("coa_metrics.api.bulk_delete_metrics._get_neptune", return_value=store),
        patch("coa_metrics.api.bulk_delete_metrics.namespace_status", return_value="DELETING"),
    ):
        response = bulk_handler(event, None)
    assert (response["statusCode"], json.loads(response["body"]), store.metrics) == (200, {"deleted": 2}, {})
    assert store.calls == [("delete_all_metrics_for_namespace", NS), ("drop_namespace_graph", NS)]


def test_delete_all_through_the_api_without_an_identity_is_refused() -> None:
    """An API request (it has a requestContext) with no caller identity is 403, as every other write."""
    with _grants(ONLY_REVENUE):
        assert _bulk({"deleteAll": True}, identity=False) == (403, {"message": "Access denied"}, ["cost", "revenue"])


def test_delete_all_by_a_caller_deletes_and_counts_readable_metrics_only() -> None:
    """A writer whose grant allows revenue: deleteAll is the world-without's answer, and the denied cost stays."""
    with _grants(ONLY_REVENUE):
        denied = _bulk({"deleteAll": True})
        assert (
            _without_denied(denied)
            == _without_denied(_bulk({"deleteAll": True}, WORLD_WITHOUT))
            == (
                200,
                {"deleted": 1},
            )
        )
    assert denied[2] == ["cost"]


def test_delete_all_by_an_unrestricted_caller_is_today_s() -> None:
    store = _Store(WITH_DENIED)
    with (
        _grants({"resourceId": NS, "role": "namespace-owner"}),
        patch("coa_metrics.api.bulk_delete_metrics._get_neptune", return_value=store),
        patch("coa_metrics.api.bulk_delete_metrics._get_opensearch", return_value=MagicMock()),
    ):
        response = bulk_handler(_event("POST", {}, {"deleteAll": True}), None)
    assert (response["statusCode"], json.loads(response["body"])) == (200, {"deleted": 2})
    # The names are listed (paged) first, their governed metrics go too (none here), then the legacy
    # subjects by those names.
    assert store.calls == [("list_metric_names", (1000, 0)), ("delete_metrics_named", 2)]
    assert store.metrics == {}


def test_report_mode_delete_all_is_today_s_and_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", "2999-01-01T00:00:00Z")  # report mode is a window with an end
    with _grants(ONLY_REVENUE), patch("coa_metrics.metric_grant.logger", new=MagicMock()) as log:
        assert _bulk({"deleteAll": True}) == (200, {"deleted": 2}, [])
    hidden = [
        (c.kwargs["surface"], c.kwargs["hidden_digests"] == _digests(c.kwargs["namespace"], ["cost"]))
        for c in log.warning.call_args_list
        if c.args == ("metric_grant_would_hide",)
    ]
    assert hidden == [("BulkDeleteMetrics", True)]


def test_an_unrestricted_writer_sees_no_change() -> None:
    with _grants({"resourceId": NS, "role": "data-steward"}):
        assert _delete("cost") == (204, {}, ["revenue"])
        assert _bulk({"filter": {"namePrefix": "c"}}) == (200, {"deleted": 1}, ["revenue"])
        assert _bulk({"names": ["cost", "cosx"]}) == (200, {"deleted": 1, "notFound": ["cosx"]}, ["revenue"])
        assert _update("cost")[0] == 200


def test_report_mode_writes_as_unrestricted_and_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", "2999-01-01T00:00:00Z")  # report mode is a window with an end
    with _grants(ONLY_REVENUE), patch("coa_metrics.metric_grant.logger", new=MagicMock()) as log:
        assert _delete("cost") == (204, {}, ["revenue"])
        assert _bulk({"filter": {"namePrefix": "c"}}) == (200, {"deleted": 1}, ["revenue"])
    hidden = [
        (c.kwargs["surface"], c.kwargs["hidden_digests"] == _digests(c.kwargs["namespace"], ["cost"]))
        for c in log.warning.call_args_list
        if c.args == ("metric_grant_would_hide",)
    ]
    assert hidden == [("DeleteMetric", True), ("BulkDeleteMetrics", True)]


@pytest.mark.parametrize("failure", [None, "legacy", "governed"])
def test_an_unrestricted_delete_all_pages_past_the_cap_and_deletes_by_the_listed_names(failure: str | None) -> None:
    """More than 10,000 legacy metrics are all listed (paged), their governed metrics all go first, and the
    legacy subjects are deleted by the listed names: one created after the listing (here, during the governed delete)
    is neither deleted nor counted, and keeps both halves."""
    names = [f"m{i:05d}" for i in range(10_005)]
    store, enveloped = _Store(names), []

    def delete_envelopes(namespace: str, listed: set[str], batch: int | None = None) -> set[str]:
        enveloped.append(len(listed))
        store.metrics["zz_late"] = store.metrics[names[0]]  # an adoption landing between the listing and the delete
        if failure == "governed":
            deleted_names.extend(names[:16])
            delete_named(namespace, deleted_names)
            raise governed_deletes.GovernedDeleteRefusedError({"statusCode": 409, "body": "in use"})
        return set()

    index = MagicMock()
    deleted_names: list[str] = []
    delete_named = store.delete_metrics_named

    def delete_batch(namespace: str, listed: list[str]) -> int:
        committed = listed[:200] if failure == "legacy" else listed
        count = delete_named(namespace, committed)
        deleted_names.extend(committed)
        if failure == "legacy":
            raise RuntimeError("metric store unavailable")
        return count

    with (
        _grants({"resourceId": NS, "role": "namespace-owner"}),
        patch("coa_metrics.api.bulk_delete_metrics._get_neptune", return_value=store),
        patch("coa_metrics.api.bulk_delete_metrics._get_opensearch", return_value=index),
        patch.object(store, "delete_metrics_named", side_effect=delete_batch),
        patch("coa_metrics.api.governed_deletes.delete_envelopes", delete_envelopes),
    ):
        response = bulk_handler(_event("POST", {}, {"deleteAll": True}), None)
    assert response["statusCode"] == {None: 200, "legacy": 503, "governed": 409}[failure]
    if failure is None:
        assert json.loads(response["body"]) == {"deleted": 10_005}
    retired = [name for call in index.delete_metric_embeddings.call_args_list for name in call.args[1]]
    assert retired == deleted_names and retired
    assert all(call.args[0] == NS for call in index.delete_metric_embeddings.call_args_list)
    assert enveloped == [10_005]
    assert set(store.metrics) == {*names, "zz_late"} - set(deleted_names)
    assert ("delete_all_metrics_for_namespace", NS) not in store.calls
