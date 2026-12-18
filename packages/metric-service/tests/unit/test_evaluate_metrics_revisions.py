# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A caller pins the revision of each object it names, and one request reads one catalog.

``segments[].expectedRevision`` and ``expectedMetricRevisions`` (metric name to revision) refuse
``revision_mismatch`` with 0 executions when the current revision differs. The handler reads the namespace
once per request, so a publication that lands mid-request changes neither the revisions checked nor the
definitions served.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.segments import encode_segment
from coa_common.governed_model.sources import Source
from coa_control_plane_server.models.evaluate_metrics_response_content import EvaluateMetricsResponseContent
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .refusal_words import ANY_REASON
from .test_evaluate_metrics_handler import CALL, CELLS, PG_ITEM, ROUTE, _Executor, _governed, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


def _catalog() -> Catalog:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    return catalog


def _publish_real(predicate: str) -> None:
    """Another writer publishes a new revision of segment ``real``."""
    catalog = _catalog()
    segment = next(s for s in catalog.segments("N1") if s.name == "real")
    doc = encode_segment(segment)
    doc["body"] = {"sql": {**doc["body"]["sql"], "predicate": predicate}}
    catalog.update("N1", "segment", segment.segment_id, doc, segment.revision, "other-writer")


def _call(call: dict[str, Any], sources: _Sources | None = None) -> tuple[dict[str, Any], _Executor]:
    executor = _Executor([CELLS])
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=sources or _Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    body: dict[str, Any] = json.loads(response["body"])
    EvaluateMetricsResponseContent.model_validate(body)
    return body, executor


def _pinned(segment_revision: int, metric_revisions: dict[str, int] | None = None) -> dict[str, Any]:
    call = {**CALL, "segments": [{"segment": "real", "expectedRevision": segment_revision}]}
    return call if metric_revisions is None else {**call, "expectedMetricRevisions": metric_revisions}


def test_a_stale_segment_revision_is_refused_with_no_execution() -> None:
    _governed()
    _publish_real("is_test <> TRUE")  # segment real is now at revision 2
    body, executor = _call(_pinned(1))
    assert (body["status"], body["code"], body["answerExecutions"]) == ("refused", "revision_mismatch", 0)
    assert executor.calls == []


def test_current_revisions_are_served() -> None:
    _governed()
    _publish_real("is_test <> TRUE")
    body, executor = _call(_pinned(2, {"revenue": 1}))
    assert (body["status"], body["answerExecutions"], len(executor.calls)) == ("ok", 1, 1)


def test_a_stale_metric_revision_is_refused_with_no_execution() -> None:
    _governed()
    body, executor = _call(_pinned(1, {"revenue": 2}))
    assert (body["status"], body["code"], body["answerExecutions"]) == ("refused", "revision_mismatch", 0)
    assert executor.calls == []


def test_a_publication_during_the_request_changes_nothing_it_uses() -> None:
    """The registry lookup runs after the catalog is read; a publication then is not seen by this request."""
    _governed()

    class _PublishingSources(_Sources):
        async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
            return await self.get_source(namespace, data_source_id)

        async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
            _publish_real("is_test = TRUE")  # lands between the catalog read and the compilation
            return await super().get_source(namespace, data_source_id)

    body, executor = _call(_pinned(1), _PublishingSources({"S1": PG_ITEM}))
    assert (body["status"], body["answerExecutions"]) == ("ok", 1)
    [(sql, _, _)] = executor.calls
    assert "FALSE" in sql and "TRUE" not in sql.replace("FALSE", "")
    assert next(s for s in _catalog().segments("N1") if s.name == "real").revision == 2  # it did land


@pytest.mark.parametrize("location", ["segment", "metric"])
def test_revision_shape_rejects_a_fractional_pin_before_comparison(location: str) -> None:
    call = {**CALL, "segments": [{"segment": "real"}]}
    if location == "segment":
        call["segments"][0]["expectedRevision"] = Decimal("1.5")
    else:
        call["expectedMetricRevisions"] = {"revenue": Decimal("1.5")}
    assert evaluate_metrics._shape_refusal(call) == {
        "status": "refused",
        "code": "invalid_shape",
        "message": ANY_REASON,  # every refusal of EvaluateMetrics carries its plain-language reason
        "answerExecutions": 0,
    }
