# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Restricted owners can poll proven current jobs without replaying free-text diagnostics."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from unittest.mock import Mock

import pytest
from coa_common import metric_grant_read
from coa_metrics import metric_grant
from coa_metrics.api import get_import_job

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]
NS = "11111111-1111-4111-8111-111111111111"
JOB_ID = "11111111-1111-4111-8111-222222222222"
PROGRESS = {"metricsTotal": 51, "metricsProcessed": 51, "metricsCreated": 50, "metricsUpdated": 1}


def event() -> dict[str, Any]:
    return {
        "pathParameters": {"namespaceId": NS, "jobId": JOB_ID},
        "requestContext": {"authorizer": {"sub": "owner", "email": "owner@example.com", "groups": ["shared"]}},
    }


def job() -> dict[str, Any]:
    return {
        "namespaceId": NS,
        "jobId": JOB_ID,
        "jobSchema": 2,
        "grantCaller": {"sub": "owner", "email": "owner@example.com", "groups": ["shared"]},
        "metricGrant": {"strict": True, "allowedMetrics": ["revenue"]},
        "status": "SUCCEEDED",
        **PROGRESS,
        "errors": ["private diagnostic from an old chunk"],
        "warnings": ["private definition from an old chunk"],
        "errorsTotal": 2,
        "warningsTotal": 3,
    }


def _poll(
    monkeypatch: pytest.MonkeyPatch,
    allowed: frozenset[str] | None,
    stored: dict[str, Any] | None,
    profile: dict | None = None,
) -> dict:
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: allowed)
    monkeypatch.setattr(metric_grant, "data_profile", lambda *_: profile)
    monkeypatch.setattr(get_import_job, "get_job", Mock(return_value=stored))
    return get_import_job.handler(event(), None)


@pytest.mark.parametrize("allowed", [["revenue"], ["revenue", "cost"]])
def test_owner_can_poll_job_while_the_whole_admission_scope_is_granted(
    allowed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    response = _poll(monkeypatch, frozenset(allowed), job())
    assert response["statusCode"] == 200, response
    body = json.loads(response["body"])
    assert body["jobId"] == JOB_ID and body["metricsProcessed"] == 51
    assert body["metricsCreated"] == 50 and body["metricsUpdated"] == 1
    assert body["errors"] and body["warnings"]
    assert "2 errors" in body["errors"][0] and "3 warnings" in body["warnings"][0]
    assert "private" not in response["body"]


@pytest.mark.parametrize(
    "changed",
    [
        {"jobSchema": 1},
        {"grantCaller": {}},
        {"grantCaller": {"sub": "other", "email": "owner@example.com", "groups": ["shared"]}},
        {"metricGrant": {"strict": False, "allowedMetrics": ["revenue"]}},
        {"metricGrant": {"strict": True, "allowedMetrics": None}},
        {"metricGrant": {"strict": True, "allowedMetrics": []}},
        {"metricGrant": {"strict": True, "allowedMetrics": "revenue"}},
        {"metricGrant": {"strict": True, "allowedMetrics": ["revenue", "cost"]}},
    ],
)
def test_unproven_or_partly_revoked_job_looks_exactly_absent(
    changed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    hidden = _poll(monkeypatch, frozenset({"revenue"}), {**job(), **changed})
    assert hidden == _poll(monkeypatch, frozenset({"revenue"}), None)
    assert hidden["statusCode"] == 404


def test_revoked_all_metrics_hides_an_owned_job(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _poll(monkeypatch, frozenset(), job())["statusCode"] == 404


def test_unrestricted_job_diagnostics_remain_available(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _poll(monkeypatch, None, job())
    assert response["statusCode"] == 200
    assert "private diagnostic" in response["body"]


def test_persisted_job_progress_is_json_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted = {**job(), **{field: Decimal(value) for field, value in PROGRESS.items()}}
    response = _poll(monkeypatch, frozenset({"revenue"}), persisted)
    assert response["statusCode"] == 200
    assert {field: json.loads(response["body"])[field] for field in PROGRESS} == PROGRESS


@pytest.mark.parametrize("profile", [{"tableAllowlist": []}, {"columnDenylist": {"orders": ["amount"]}}])
def test_data_restricted_owner_receives_job_progress_and_diagnostic_counts_only(
    monkeypatch: pytest.MonkeyPatch, profile: dict
) -> None:
    stored = {**job(), "metricGrant": {"strict": True, "allowedMetrics": None}}
    response = _poll(monkeypatch, None, stored, profile)
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["metricsProcessed"] == 51 and "2 errors" in body["errors"][0] and "3 warnings" in body["warnings"][0]
    assert "private" not in response["body"]
    assert _poll(monkeypatch, None, {**stored, "grantCaller": {"sub": "other"}}, profile) == _poll(
        monkeypatch, None, None, profile
    )
