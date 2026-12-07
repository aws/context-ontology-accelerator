# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A queued import re-reads its namespace's status before each chunk and stops once the namespace is not ACTIVE."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.dao import DynamoDBDAO
from coa_metrics.api import import_worker
from coa_metrics.api.import_job_store import OffsetClaimState

pytestmark = [pytest.mark.unit, pytest.mark.real_namespace_status]

JOB = {
    "jobId": "job-1",
    "namespaceId": "ns-1",
    "status": "IN_PROGRESS",
    "s3Key": "ns-1/imports/jobs/source.yaml",
    "metricsTotal": 120,
    "metricsProcessed": 50,
    "nextOffset": 50,
    "chunkSize": 50,
    "processedOffsets": [0],
}
KEY = {"PK": "NS#ns-1", "SK": "METADATA"}
MESSAGE = {"namespaceId": "ns-1", "jobId": "job-1", "s3Key": JOB["s3Key"], "offset": 50, "chunkSize": 50}


def _chunk(namespace: dict[str, Any] | None | Exception) -> tuple[MagicMock, MagicMock, MagicMock]:
    read = MagicMock(side_effect=namespace) if isinstance(namespace, Exception) else MagicMock(return_value=namespace)
    with (
        patch.dict("os.environ", {"NAMESPACES_TABLE": "namespaces", "AWS_REGION": "us-east-1"}),
        patch.object(DynamoDBDAO, "__init__", lambda self, *a, **k: None),
        patch.object(DynamoDBDAO, "get", read),
        patch.object(import_worker, "get_job", return_value=dict(JOB)),
        patch.object(
            import_worker, "claim_job_offset", return_value=MagicMock(state=OffsetClaimState.NOT_ACTIVE)
        ) as claim,
        patch.object(import_worker, "fail_job", return_value=True) as fail,
    ):
        import_worker._process_chunk(MESSAGE)
    return read, claim, fail


@pytest.mark.parametrize(
    "record", [{**KEY, "status": "ARCHIVED"}, {**KEY, "status": "DELETING"}, None], ids=["archived", "deleting", "gone"]
)
def test_a_namespace_that_is_no_longer_active_stops_the_import_before_its_next_chunk(record: dict | None) -> None:
    read, claim, fail = _chunk(record)
    read.assert_called_once_with(KEY, consistent_read=True)
    claim.assert_not_called()
    fail.assert_called_once_with("ns-1", "job-1", import_worker.NAMESPACE_NOT_ACTIVE_ERROR, require_idle=True)


def test_an_unreadable_namespace_status_is_retried_not_written_through() -> None:
    with pytest.raises(RuntimeError):
        _chunk(RuntimeError("dynamodb unavailable"))


@pytest.mark.parametrize(
    "record",
    [{**KEY, "status": "ACTIVE"}, {**KEY}],
    ids=["active", "no-status-attribute"],
)
def test_an_active_namespace_or_one_without_a_status_keeps_importing(record: dict[str, Any]) -> None:
    _, claim, fail = _chunk(record)
    claim.assert_called_once()
    fail.assert_not_called()
