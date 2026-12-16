# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every import binds definitions only to an APPROVED or COMPLETED source, as Create/UpdateMetric and OSI import do.

A metric author without manageSource must not be able to bind metrics to a source the steward rejected or has not
reviewed. The governed imports are all or nothing, so an unapproved source refuses the whole import with a 400 that
names the source and its status, and nothing is written. A dry run answers the same refusal as a finding, 200
``{valid: false, code: invalid_dataset}``, and writes nothing either.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_metrics.governed_store import NeptuneEnvelopeStore

from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources
from .test_governed_model_import_route import AFFINITY, IMPORT_ROUTE, SOURCE
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

VALIDATE_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents&dryRun=true"
IMPORT_NATIVE = "/namespaces/{namespaceId}/import-metrics?documentFormat=coa-native"
IMPORT_OSSIE = "/namespaces/{namespaceId}/import-metrics?documentFormat=ossie"
UNAPPROVED = ["PENDING", "REJECTED", "FAILED", None]


def _send(resource: str, body: object, status: str | None) -> tuple[int, Any]:
    row = {**SOURCE, **({} if status is None else {"status": status})}
    event = {
        "httpMethod": "POST",
        "resource": resource,
        "pathParameters": {"namespaceId": "N1"},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({SOURCE["sourceId"]: row})):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _governed() -> dict[str, Any]:
    return {"dataSourceId": SOURCE["sourceId"], "documents": AFFINITY["documents"], "loss": []}


def _native() -> dict[str, Any]:
    content = {
        "format": "coa-native-governed-model",
        "schema": "urn:coa:schema:governed-model:1",
        "formatVersion": 1,
        "name": "N1",
        "documents": AFFINITY["documents"],
        "loss": [],
    }
    return {"content": json.dumps(content)}


def _ossie() -> dict[str, Any]:
    document = {"version": "0.2.0.dev0", "name": "N1", "datasets": [{"name": "d", "source": "s.t"}]}
    return {"content": json.dumps(document), "dataSourceId": SOURCE["sourceId"]}


ROUTES = {
    "governed-model": (IMPORT_ROUTE, _governed),
    "coa-native": (IMPORT_NATIVE, _native),
    "ossie": (IMPORT_OSSIE, _ossie),
}


def _stored() -> str:
    return repr(NeptuneEnvelopeStore(["N1"]).snapshot())


@pytest.mark.parametrize("status", UNAPPROVED)
@pytest.mark.parametrize("route", list(ROUTES))
def test_an_unapproved_source_refuses_the_import_and_writes_nothing(route: str, status: str | None) -> None:
    resource, body = ROUTES[route]
    before = _stored()
    code, answer = _send(resource, body(), status)
    assert code == 400, answer
    assert SOURCE["sourceId"] in answer["message"]
    assert (status or "UNKNOWN") in answer["message"]
    assert _stored() == before


@pytest.mark.parametrize("status", UNAPPROVED)
def test_validation_says_the_import_would_be_refused(status: str | None) -> None:
    before = _stored()
    code, answer = _send(VALIDATE_ROUTE, _governed(), status)
    assert code == 200, answer
    assert answer["valid"] is False and answer["code"] == "invalid_dataset", answer
    assert SOURCE["sourceId"] in answer["message"]
    assert (status or "UNKNOWN") in answer["message"]
    assert _stored() == before


@pytest.mark.parametrize("status", ["APPROVED", "COMPLETED"])
@pytest.mark.parametrize("route", ["governed-model", "coa-native"])
def test_an_approved_source_imports(route: str, status: str) -> None:
    resource, body = ROUTES[route]
    code, answer = _send(resource, body(), status)
    assert code == 200, answer
