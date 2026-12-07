# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every metric surface establishes current authority before reading or replaying an answer."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import Mock

import pytest
from coa_common import idempotency, metric_grant_read
from coa_metrics.api import create_metric, get_import_job, import_osi, validate_metric

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

NS = "11111111-1111-4111-8111-111111111111"


def _event() -> dict[str, Any]:
    return {
        "pathParameters": {"namespaceId": NS, "jobId": "11111111-1111-4111-8111-222222222222"},
        "requestContext": {"authorizer": {"sub": "analyst", "userId": "analyst"}},
        "body": json.dumps({"clientToken": "retry", "name": "revenue"}),
    }


@pytest.mark.parametrize("module", [create_metric, validate_metric, get_import_job])
@pytest.mark.parametrize("failure,status", [("identity", 403), ("read", 503)])
def test_metric_entrypoints_fail_closed_before_catalog_access(
    module: Any, failure: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = metric_grant_read.NoCallerIdentityError() if failure == "identity" else metric_grant_read.GrantReadError()
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", Mock(side_effect=error))
    if module is get_import_job:
        lookup = Mock(return_value={"jobId": "job", "status": "SUCCEEDED", "warnings": ["secret metric"]})
        monkeypatch.setattr(module, "get_job", lookup)
    else:
        lookup = Mock(return_value=({}, None))
        monkeypatch.setattr(module, "parse_json_body", lookup)
    event = _event()
    event["body"] = "{}"  # No token: this exercises the handler, not the idempotency store.
    response = module.handler(event, None)
    assert response["statusCode"] == status, response
    lookup.assert_not_called()


@pytest.mark.parametrize("module", [create_metric, import_osi])
@pytest.mark.parametrize("failure,status", [("identity", 403), ("read", 503)])
def test_current_grant_is_checked_before_idempotent_response_replay(
    module: Any, failure: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = metric_grant_read.NoCallerIdentityError() if failure == "identity" else metric_grant_read.GrantReadError()
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", Mock(side_effect=error))
    cached = Mock(return_value={"statusCode": 201, "body": '{"metric":{"name":"secret"}}'})
    monkeypatch.setattr(idempotency, "idempotent_create", cached)
    response = module.handler(_event(), None)
    assert response["statusCode"] == status, response
    cached.assert_not_called()


def test_inline_import_checks_write_targets_up_to_the_inline_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from .test_metric_authorization_matrix import OSI

    content = OSI.format(name="revenue")
    monkeypatch.setattr(import_osi, "MAX_IMPORT_PARSE_BYTES", len(content.encode()) - 1)
    grant = Mock(strict=True, allowed=frozenset({"revenue"}))
    import_osi._require_write_targets({"body": json.dumps({"content": content})}, grant)
    grant.require_write.assert_called_once_with("revenue")


@pytest.mark.usefixtures("no_data_grant")
def test_a_restricted_caller_cannot_read_an_unscoped_import_jobs_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset({"revenue"}))
    lookup = Mock(return_value={"jobId": "job", "status": "SUCCEEDED", "warnings": ["cost already exists"]})
    monkeypatch.setattr(get_import_job, "get_job", lookup)
    hidden = get_import_job.handler(_event(), None)
    lookup.return_value = None
    absent = get_import_job.handler(_event(), None)
    assert hidden == absent
    assert hidden["statusCode"] == 404
    assert lookup.call_count == 2
