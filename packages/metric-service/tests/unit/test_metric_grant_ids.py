# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metric ids and names authorize the same current target, without authorizing a new name."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from coa_common import metric_grant_read
from coa_common.constants import governed_envelope_graph
from coa_metrics import governed_store, metric_grant, neptune_client

pytestmark = [
    pytest.mark.unit,
    pytest.mark.real_metric_grants,
    pytest.mark.usefixtures("real_metric_identity_index", "no_data_grant"),
]


NS = "NS"
ID = "01K00000000000000000000000"
EVENT = {"pathParameters": {"namespaceId": NS}, "requestContext": {"authorizer": {"sub": "caller"}}}


def _index(monkeypatch: pytest.MonkeyPatch, key: str | None = ID, kind: str = "metric") -> Mock:
    values = {
        "g": governed_envelope_graph(NS),
        "key": key,
        "kind": kind,
        "envelope": json.dumps({"formatVersion": 1, "revision": 1, "kind": kind, "document": {"name": "revenue"}}),
    }
    query = Mock(return_value={"results": {"bindings": [{k: {"value": v} for k, v in values.items()}] if key else []}})
    monkeypatch.setattr(neptune_client, "_sparql_query", query)
    return query


@pytest.mark.parametrize("object_id", [ID, "metric_key"])
def test_existing_id_grant_authorizes_its_current_name_only(object_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    kind = "metric"
    query = _index(monkeypatch, object_id, kind)
    neptune = Mock()
    neptune.list_metric_names.return_value = []
    monkeypatch.setattr(neptune_client, "MetricNeptuneClient", lambda: neptune)
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset({object_id}))
    grant = metric_grant.for_caller(EVENT, NS, "GetMetric")
    assert grant.permits("revenue")
    grant.require_write("revenue", object_id)
    with pytest.raises(metric_grant.GrantRefusedError) as refused:
        grant.require_write("cost", object_id)
    assert refused.value.response["statusCode"] == 403
    assert governed_envelope_graph(NS) in query.call_args.args[0]
    assert object_id in query.call_args.args[0]


def test_segment_id_does_not_authorize_an_unrelated_metric_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _index(monkeypatch, ID, "segment")
    neptune = Mock()
    neptune.list_metric_names.return_value = []
    monkeypatch.setattr(neptune_client, "MetricNeptuneClient", lambda: neptune)
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset({ID}))
    grant = metric_grant.for_caller(EVENT, NS, "GetMetric")
    assert not grant.permits("revenue")
    assert grant.permits_object("revenue", ID)


def test_metric_id_alias_does_not_authorize_an_unrelated_segment_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _index(monkeypatch)
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset({ID}))
    grant = metric_grant.for_caller(EVENT, NS, "GetMetric")
    assert grant.permits("revenue")
    assert not grant.permits_object("revenue", "other-segment", kind="segment")


def test_explicit_ungranted_key_cannot_use_a_granted_name() -> None:
    grant = metric_grant.MetricGrant("ImportMetrics", NS, frozenset({"revenue"}), True)
    with pytest.raises(metric_grant.GrantRefusedError) as refused:
        grant.require_write("revenue", "ungranted-key")
    assert refused.value.response["statusCode"] == 403


@pytest.mark.parametrize("object_id", [ID, "segment_key"])
def test_existing_segment_id_authorizes_its_current_name_only_within_that_target(
    object_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _index(monkeypatch, object_id, "segment")
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset({object_id}))
    grant = metric_grant.for_caller(EVENT, NS, "ImportMetrics")
    grant.require_write("revenue", object_id, kind="segment")
    assert not grant.permits("revenue")
    with pytest.raises(metric_grant.GrantRefusedError):
        grant.require_write("cost", object_id, kind="segment")


def test_legacy_projection_id_authorizes_its_current_name(monkeypatch: pytest.MonkeyPatch) -> None:
    metric_id = governed_store.metric_store_id(NS, "revenue")
    _index(monkeypatch, None)
    neptune = Mock()
    neptune.list_metric_names.side_effect = lambda namespace, limit, offset: ["cost", "revenue"] if offset == 0 else []
    monkeypatch.setattr(neptune_client, "MetricNeptuneClient", lambda: neptune)
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset({metric_id}))
    grant = metric_grant.for_caller(EVENT, NS, "GetMetric")
    assert grant.permits("revenue") and not grant.permits("cost")


def test_legacy_projection_scan_stops_when_the_last_requested_id_is_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metric_id = governed_store.metric_store_id(NS, "revenue")
    _index(monkeypatch, None)
    neptune = Mock()
    neptune.list_metric_names.side_effect = [
        ["revenue", *[f"other_{index}" for index in range(999)]],
        AssertionError("resolved identifiers must not trigger another page"),
    ]
    monkeypatch.setattr(neptune_client, "MetricNeptuneClient", lambda: neptune)
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset({metric_id}))
    grant = metric_grant.for_caller(EVENT, NS, "GetMetric")
    assert grant.permits("revenue")
    neptune.list_metric_names.assert_called_once_with(NS, limit=1000, offset=0)


def test_legacy_uri_grant_names_the_same_namespace_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        metric_grant_read,
        "allowed_metrics",
        lambda *_: frozenset({neptune_client._metric_uri(NS, "revenue"), neptune_client._metric_uri("other", "cost")}),
    )
    grant = metric_grant.for_caller(EVENT, NS, "GetMetric")
    assert grant.permits("revenue") and not grant.permits("cost")


def test_legacy_serve_id_names_the_same_namespace_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset({f"{NS}:revenue", "other:cost"}))
    grant = metric_grant.for_caller(EVENT, NS, "GetMetric")
    assert grant.permits("revenue") and not grant.permits("cost")


def test_failed_id_resolution_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset({ID}))
    monkeypatch.setattr(neptune_client, "_sparql_query", Mock(side_effect=RuntimeError("private backend fault")))
    with pytest.raises(metric_grant.GrantRefusedError) as refused:
        metric_grant.for_caller(EVENT, NS, "GetMetric")
    assert refused.value.response["statusCode"] == 503
    assert "private backend" not in refused.value.response["body"]


def test_large_name_or_key_grant_uses_one_bounded_identity_read(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = {f"metric_key_{index}" for index in range(1000)}
    query = _index(monkeypatch, None)
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset(keys))
    grant = metric_grant.for_caller(EVENT, NS, "ListMetrics")
    assert grant.allowed == frozenset(keys)
    query.assert_called_once()
    assert "LIMIT 2001" in query.call_args.args[0]


@pytest.mark.parametrize("allowed", [None, frozenset()])
def test_unrestricted_and_empty_grants_skip_the_identity_read(
    allowed: frozenset[str] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    query = _index(monkeypatch, None)
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: allowed)
    grant = metric_grant.for_caller(EVENT, NS, "ListMetrics")
    assert grant.allowed == allowed
    query.assert_not_called()


@pytest.mark.parametrize("exists", [False, True])
def test_job_entry_resolves_legacy_id_only_against_the_named_existing_metric(monkeypatch, exists):
    metric_id = governed_store.metric_store_id(NS, "revenue")
    _index(monkeypatch, None)
    neptune = Mock()
    neptune.list_metric_names.return_value = ["revenue"] if exists else []
    monkeypatch.setattr(neptune_client, "MetricNeptuneClient", lambda: neptune)
    grant = metric_grant._resolved_grant(frozenset({metric_id}), NS, "ImportOsi", True, entry_name="revenue")
    assert grant.permits("revenue") is exists
    neptune.list_metric_names.assert_called_once_with(NS, limit=1, name="revenue")
    neptune.reset_mock()
    other = metric_grant._resolved_grant(frozenset({metric_id}), NS, "ImportOsi", True, entry_name="other")
    assert not other.permits("other")
    neptune.list_metric_names.assert_not_called()
