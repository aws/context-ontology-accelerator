# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A cached CreateMetric or ImportOsi answer replays only under the authority it was created with.

The ``clientToken`` record is bound to the caller's current strict allowlist (``metric_grant.replay_context``), so
narrowing the grant, even to a list that still names the metric, stops the replay and restoring it resumes it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common import metric_grant_read
from coa_common.testing import mock_idempotency_table
from coa_metrics import metric_grant
from coa_metrics.api import create_metric

from . import h2_recorder as h2
from .test_metric_authorization_matrix import OSI, RAW

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

NAME = "fresh_metric"
TOKEN = "retry-0001"
OUTCOMES = {
    "create": (h2.METRICS, {**RAW, "name": NAME, "clientToken": TOKEN}, 201),
    "import-osi": (
        "/namespaces/{namespaceId}/import-osi",
        {"content": OSI.format(name=NAME), "clientToken": TOKEN},
        200,
    ),
}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)  # moto answers AWS's own endpoints
    monkeypatch.setenv("IDEMPOTENCY_TABLE", "test-idempotency")
    # The moto table lives in us-east-1: pin the client's region (and fake credentials) as the other idempotency
    # tests do, or a shell with another AWS_REGION answers "idempotency store unavailable".
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    quiet = {"_get_opensearch": MagicMock(), "_get_eventbridge": MagicMock()}
    with (
        mock_idempotency_table("test-idempotency"),
        h2.built("sql-metrics-mixed"),
        patch.multiple(create_metric, **quiet),
    ):
        yield


def _retry(operation: str, allowed: list[str] | None) -> dict[str, Any]:
    resource, body, _ = OUTCOMES[operation]
    with h2._caller(allowed):
        return h2._send("POST", resource, body)


def _created_once() -> None:
    listed = h2._send("GET", h2.METRICS)["body"]["metrics"]
    assert [m["name"] for m in listed].count(NAME) == 1


@pytest.mark.parametrize("operation", OUTCOMES)
@pytest.mark.parametrize("first", [[NAME, "revenue"], None], ids=["restricted", "unrestricted"])
def test_a_retry_after_the_grant_is_narrowed_is_not_served_the_cached_answer(
    world: None, operation: str, first: list[str] | None
) -> None:
    created = _retry(operation, first)
    assert created["status"] == OUTCOMES[operation][2], created
    narrowed = _retry(operation, [NAME])
    assert narrowed != created
    assert narrowed["status"] == 409, narrowed
    assert NAME not in json.dumps(narrowed["body"])
    assert _retry(operation, first) == created  # the same authority replays it
    _created_once()


@pytest.mark.parametrize("operation", OUTCOMES)
def test_a_retry_after_the_metric_is_revoked_is_refused_though_its_answer_is_cached(
    world: None, operation: str
) -> None:
    created = _retry(operation, [NAME, "revenue"])
    assert created["status"] == OUTCOMES[operation][2], created
    for revoked in (["revenue"], []):
        assert _retry(operation, revoked) == {"status": 403, "body": {"message": "Access denied"}}


@pytest.mark.usefixtures("job_role_policies")
def test_a_job_s_owner_grant_is_read_strict_again_as_soon_as_report_mode_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    job = {"grantCaller": {"sub": "owner"}}
    monkeypatch.setattr(
        metric_grant_read,
        "caller_grants",
        lambda *_: [
            {"resourceId": h2.NS, "role": "data-steward", "principalKey": "User::owner", "allowedMetrics": ["revenue"]}
        ],
    )
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", "2999-01-01")
    during = metric_grant.for_job(job, h2.NS, "ImportOsi")
    assert during.permits("cost") and not during.strict
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", "2000-01-01")
    after = metric_grant.for_job(job, h2.NS, "ImportOsi")
    assert after.strict and not after.permits("cost") and after.permits("revenue")
