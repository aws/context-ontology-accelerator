# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""UpdateMetric never silently turns a stored fragment metric into raw SQL.

A v0.3.11 client knows only raw SQL metrics: its GET-then-PUT, or its POST-409-then-PUT, sends an ``expression`` and
no ``fragment``. Over a stored fragment metric that body is refused 409 ``kind_mismatch`` and nothing changes. A
caller that knows metrics have kinds opts in with ``?view=models`` and gets the conversion and its
``raw_sql_conversion`` warning.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from coa_metrics.api import update_metric

from . import golden_compat as gc
from . import h2_recorder as h2
from .interchange_fixtures import dispatch
from .test_one_writer import FRAGMENT, RAW, _envelopes, _subject, world  # noqa: F401  (world: the local store)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("world")]

AS_RAW_SQL = {k: v for k, v in RAW.items() if k != "name"} | {"sourceTable": "members"}


def _put(name: str, body: dict[str, Any], view: str | None = None) -> dict[str, Any]:
    response = dispatch(
        {
            "httpMethod": "PUT",
            "resource": h2.METRIC,
            "pathParameters": {"namespaceId": h2.NS, "name": name},
            "queryStringParameters": {"view": view} if view is not None else None,
            "body": json.dumps(body),
            "requestContext": {"authorizer": {"principalId": gc.PRINCIPAL, "email": gc.PRINCIPAL}},
        }
    )
    return {**response, "body": json.loads(response["body"] or "null")}


def _stored() -> tuple[Any, Any, Any]:
    """Everything an update could change: the envelopes, the metric-store subject and the default read."""
    read = h2._send("GET", h2.METRIC, name="affinity_to")
    return _envelopes(), _subject("affinity_to"), read


@pytest.fixture
def fragment_metric(world: None) -> None:  # noqa: F811
    assert h2._send("POST", h2.METRICS, FRAGMENT)["status"] == 201


@pytest.mark.usefixtures("fragment_metric")
@pytest.mark.parametrize("view", [None, "metrics"])
def test_an_expression_body_over_a_fragment_metric_is_refused_and_changes_nothing(view: str | None) -> None:
    before = _stored()
    update_metric._get_eventbridge.reset_mock()  # the create's announcement
    refused = _put("affinity_to", AS_RAW_SQL, view)
    assert refused["statusCode"] == 409, refused
    assert refused["headers"]["X-Amzn-ErrorType"] == "ConflictError"
    assert refused["body"]["code"] == "kind_mismatch"
    message = refused["body"]["message"]
    assert "fragment metric" in message and "?view=models" in message and "affinity_to" in message
    assert _stored() == before
    assert before[2]["body"]["model"]["kind"] == "fragment"
    update_metric._get_eventbridge.assert_not_called()


@pytest.mark.usefixtures("fragment_metric")
@pytest.mark.parametrize("view", ["models", "model"])
def test_view_models_opts_in_to_the_conversion_and_warns(view: str) -> None:
    converted = _put("affinity_to", AS_RAW_SQL, view)
    assert converted["statusCode"] == 200, converted
    assert "raw_sql_conversion" in [w["field"] for w in converted["body"]["warnings"]]
    assert "metric" in converted["body"] and "model" not in converted["body"]
    read = h2._send("GET", h2.METRIC, name="affinity_to")
    assert read["body"]["model"]["kind"] == "raw" and "fragment" not in read["body"]["model"]


@pytest.mark.usefixtures("fragment_metric")
def test_a_body_that_sends_the_fragment_needs_no_opt_in() -> None:
    body = copy.deepcopy(FRAGMENT)
    body.pop("name")
    body["description"] = "Changed"
    updated = _put("affinity_to", body)
    assert updated["statusCode"] == 200, updated
    assert updated["body"]["model"]["kind"] == "fragment"
    assert "raw_sql_conversion" not in [w["field"] for w in updated["body"].get("warnings", [])]


@pytest.mark.usefixtures("fragment_metric")
def test_an_unknown_view_is_refused_before_anything_is_read() -> None:
    before = _stored()
    refused = _put("affinity_to", AS_RAW_SQL, "all")
    assert refused["statusCode"] == 400, refused
    assert refused["headers"]["X-Amzn-ErrorType"] == "ValidationError"
    assert refused["body"]["message"] == "view must be 'metrics' or 'models'"
    assert _stored() == before


def test_a_raw_sql_metric_is_replaced_without_an_opt_in() -> None:
    assert h2._send("POST", h2.METRICS, RAW)["status"] == 201
    updated = _put("orders_total", {k: v for k, v in RAW.items() if k != "name"} | {"description": "Changed"})
    assert updated["statusCode"] == 200, updated
    assert updated["body"]["metric"]["description"] == "Changed"
    assert "raw_sql_conversion" not in [w["field"] for w in updated["body"].get("warnings", [])]


def test_a_missing_metric_is_404_not_a_kind_mismatch() -> None:
    missing = _put("nowhere", AS_RAW_SQL)
    assert missing["statusCode"] == 404
    assert missing["headers"]["X-Amzn-ErrorType"] == "NotFoundError"


@pytest.mark.real_metric_grants
@pytest.mark.usefixtures("fragment_metric")
def test_a_fragment_metric_outside_the_grant_is_refused_before_its_kind_is_read() -> None:
    """The grant's write refusal comes first, so a caller who may not write the metric never learns its kind."""
    before = _stored()
    with h2.grant_row(role="data-steward", allowedMetrics=["some_other_metric"]):
        refused = _put("affinity_to", AS_RAW_SQL)
    assert refused["statusCode"] == 403, refused
    assert refused["body"] == {"message": "Access denied"}
    assert _stored() == before
