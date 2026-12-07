# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The interchange exports read only the metric-store metrics the caller's grant names.

A scoped grant scopes the export report's metric-store reads themselves, as export-osi does, so a hidden metric's
definition is never parsed for a caller who may not know it exists, and the answer is the one a namespace without the
hidden metric gives, including its zero ``withheld`` count.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_metrics.neptune_client import MetricNeptuneClient

from .interchange_fixtures import dispatch
from .test_allowed_metrics import USER, _grants, _metric
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401  (the RRM table and DAO stub, autouse)
from .test_d1_deletes_clean_up import DELETED, _Registry
from .test_d1_governed_delete_grants import _grant
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune"), pytest.mark.real_metric_grants]

ROUTES = [
    "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie",
    "/namespaces/{namespaceId}/export-metrics?documentFormat=coa-native",
]


def _get(resource: str, query: dict[str, str] | None = None) -> tuple[int, Any]:
    event = {
        "httpMethod": "GET",
        "resource": resource,
        "pathParameters": {"namespaceId": DELETED},
        "queryStringParameters": query,
        "body": None,
        "requestContext": {"authorizer": dict(USER)},
    }
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"] or "null")


def _read_names(resource: str, query: dict[str, str] | None = None) -> tuple[tuple[int, Any], list[str | None]]:
    """The answer, and each metric-store metric whose definition the export read (None: every one at once)."""
    read: list[str | None] = []
    get_metric, get_bulk = MetricNeptuneClient.get_metric, MetricNeptuneClient.get_metrics_bulk

    def one(self: MetricNeptuneClient, namespace: str, name: str) -> Any:
        read.append(name)
        return get_metric(self, namespace, name)

    def bulk(self: MetricNeptuneClient, namespace: str, names: list[str] | None = None) -> Any:
        read.extend(names if names is not None else [None])
        return get_bulk(self, namespace, names=names)

    with (
        patch.object(MetricNeptuneClient, "get_metric", one),
        patch.object(MetricNeptuneClient, "get_metrics_bulk", bulk),
    ):
        answer = _get(resource, query)
    return answer, read


def _seed() -> None:
    """Two metric-store metrics on the registered SQL source S1."""
    for name in ("revenue", "cost"):
        MetricNeptuneClient().create_metric(DELETED, replace(_metric(name), data_source_id="S1"))


@pytest.mark.parametrize("query", [None, {"fragmentMetrics": "true"}])
@pytest.mark.parametrize("resource", ROUTES)
def test_a_hidden_metric_s_definition_is_never_read(resource: str, query: dict[str, str] | None) -> None:
    _seed()
    client = MetricNeptuneClient()
    if resource.endswith("coa-native"):
        query = None
    with _grant("revenue"):
        with_hidden, read = _read_names(resource, query)
    assert "cost" not in read and None not in read
    client.delete_metric(DELETED, "cost")
    with _grant("revenue"):
        without = _get(resource, query)
    assert with_hidden[0] == 200, with_hidden
    assert _unwithheld(without) == _unwithheld(with_hidden)
    assert with_hidden[1]["withheld"] == without[1]["withheld"] == 0
    assert without == with_hidden


def _unwithheld(answer: tuple[int, Any]) -> tuple[int, Any]:
    status, body = answer
    return status, {k: v for k, v in body.items() if k != "withheld"}


@pytest.mark.parametrize("resource", ROUTES[:1])
def test_an_unrestricted_export_still_reads_every_metric(resource: str) -> None:
    _seed()
    with _grants({"resourceId": DELETED, "role": "data-steward"}):
        _, read = _read_names(resource)
    assert None in read  # an unscoped grant still reads the namespace: nothing it may read is left out
