# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The namespace gate answers 503 for a grant it can't read and 502 for a grant read that fails, and counts both on
the grant-read-failure metric.

metric-service answers 503 for the same grant; serve used to read it as unrestricted. Every failure is counted as
``MetricGrantReadFailed`` in ``COA/MetricService``, the metric the metric API's grant-read alarm watches, so a
throttled grant table is counted, not only logged.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from coa_serve import main, role_resolver

pytestmark = pytest.mark.unit

NS = "ns-123"


def _dao(grant: dict) -> MagicMock:
    dao = MagicMock()
    dao.query_all.side_effect = lambda params: (
        [{"role": "namespace-viewer", "resourceId": NS, **grant}]
        if params.expression_values[":pk"] == "User::alice"
        else []
    )
    return dao


def _emitted(capsys) -> list[tuple[str, str]]:
    emitted = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"_aws"')]
    return [
        (m["_aws"]["CloudWatchMetrics"][0]["Namespace"], m["_aws"]["CloudWatchMetrics"][0]["Metrics"][0]["Name"])
        for m in emitted
    ]


def test_an_unreadable_grant_is_a_503_counted_on_the_grant_read_failure_metric(capsys) -> None:
    orchestrator = MagicMock()
    with (
        patch.dict("os.environ", {"RRM_TABLE_NAME": "rrm"}),
        patch.object(role_resolver, "DynamoDBDAO", return_value=_dao({"allowedMetrics": {"revenue"}})),
        patch.object(main, "_orchestrator", orchestrator),
    ):
        profile, error = asyncio.run(main._authorize_namespace_access(NS, "alice", "alice@x.com", [], {}, "r1"))
    assert profile is None
    assert error is not None and error["statusCode"] == 503
    orchestrator.authorize_namespace.assert_not_called()
    assert _emitted(capsys) == [("COA/MetricService", "MetricGrantReadFailed")]


def test_a_missing_grant_table_is_503_before_namespace_authorization(capsys) -> None:
    orchestrator = MagicMock()
    with (
        patch.dict("os.environ", {"RRM_TABLE_NAME": ""}),
        patch.object(main, "_orchestrator", orchestrator),
    ):
        profile, error = asyncio.run(main._authorize_namespace_access(NS, "alice", "alice@x.com", [], {}, "r1"))
    assert profile is None
    assert error is not None and error["statusCode"] == 503
    orchestrator.authorize_namespace.assert_not_called()
    assert _emitted(capsys) == [("COA/MetricService", "MetricGrantReadFailed")]


def test_a_throttled_grant_read_is_a_503_counted_on_the_grant_read_failure_metric(capsys) -> None:
    dao = MagicMock()
    dao.query_all.side_effect = ClientError(
        {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "Rate exceeded"}}, "Query"
    )
    orchestrator = MagicMock()
    with (
        patch.dict("os.environ", {"RRM_TABLE_NAME": "rrm"}),
        patch.object(role_resolver, "DynamoDBDAO", return_value=dao),
        patch.object(main, "_orchestrator", orchestrator),
    ):
        profile, error = asyncio.run(main._authorize_namespace_access(NS, "alice", "alice@x.com", [], {}, "r1"))
    assert profile is None
    assert error is not None and error["statusCode"] == 503
    orchestrator.authorize_namespace.assert_not_called()
    assert _emitted(capsys) == [("COA/MetricService", "MetricGrantReadFailed")]


def test_a_failed_grant_read_without_a_namespace_is_counted_and_raised(capsys) -> None:
    dao = MagicMock()
    dao.query_all.side_effect = ClientError(
        {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "Rate exceeded"}}, "Query"
    )
    with (
        patch.dict("os.environ", {"RRM_TABLE_NAME": "rrm"}),
        patch.object(role_resolver, "DynamoDBDAO", return_value=dao),
        pytest.raises(ClientError),
    ):
        asyncio.run(main._resolve_unscoped_profile("alice", [], "", "alice@x.com"))
    assert _emitted(capsys) == [("COA/MetricService", "MetricGrantReadFailed")]
