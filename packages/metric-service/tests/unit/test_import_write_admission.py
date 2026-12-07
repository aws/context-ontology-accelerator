# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every OSI metric target is authorized before conflicts, queue admission or cached replay."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from coa_common import idempotency, metric_grant_read
from coa_metrics.api import import_osi
from coa_metrics.api.import_s3_key import upload_key

from .test_allowed_metrics_import import NS, OSI

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]


@pytest.mark.parametrize("allowed", [[], ["revenue"]])
def test_ungranted_osi_target_is_403_before_any_metric_lookup(
    allowed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset(allowed))
    catalog = Mock(side_effect=AssertionError("a forbidden target reached the metric catalog"))
    monkeypatch.setattr(import_osi, "_get_neptune", catalog)
    event = {
        "pathParameters": {"namespaceId": NS},
        "requestContext": {"authorizer": {"sub": "caller"}},
        "body": json.dumps({"content": OSI}),
    }
    response = import_osi.handler(event, None)
    assert response["statusCode"] == 403
    assert json.loads(response["body"]) == {"message": "Access denied"}
    catalog.assert_not_called()


@pytest.mark.parametrize("uploaded", [False, True])
def test_ungranted_osi_target_is_403_before_cached_replay(uploaded: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset({"revenue"}))
    cache = Mock(return_value={"statusCode": 200, "body": '{"warnings":["cost already exists"]}'})
    monkeypatch.setattr(idempotency, "idempotent_create", cache)
    monkeypatch.setattr(import_osi, "_uploaded", lambda _: OSI)
    key = upload_key(NS, "caller", "0b6a4a9e-2f0e-4a59-9d7c-2b1f4f0d7a11", "request.yaml")
    body = {"s3Key": key} if uploaded else {"content": OSI}
    event = {
        "pathParameters": {"namespaceId": NS},
        "requestContext": {"authorizer": {"sub": "caller"}},
        "body": json.dumps({**body, "clientToken": "retry"}),
    }
    response = import_osi.handler(event, None)
    assert response["statusCode"] == 403
    cache.assert_not_called()
